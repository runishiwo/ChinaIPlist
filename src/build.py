import ipaddress
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from netaddr import IPNetwork, IPSet, cidr_merge, AddrFormatError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ================= 配置区 =================
SOURCE_FILE = "data/sources.txt"
# 黑名单源（可选）：聚合出的 CN 网段会先剔除其中的黑名单网段再输出
BLACKLIST_FILE = "data/blacklist.txt"
OUT_V4 = "cn_v4.txt"
OUT_V6 = "cn_v6.txt"
OUT_ALL = "cnip.txt"

# ---- 防呆阈值 ----
# 聚合后条数低于该值视为异常，直接中止构建（不写文件、不提交，保留线上旧列表）
MIN_V4_COUNT = 6000
MIN_V6_COUNT = 1000
# 与仓库中已有结果相比，允许的最大缩水比例（0.05 = 5%）
MAX_SHRINK_RATIO = 0.05

# 获取北京时间 (UTC+8)
def get_beijing_time():
    tz_bj = timezone(timedelta(hours=8))
    return datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")

def build_session():
    """带自动重试的 requests Session，缓解单源网络抖动"""
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (GitHubActions; ChinaIPList-Builder)"
    })
    return session

def fetch_ips(session, url):
    """
    拉取远程 IP 列表。
    成功返回行列表；拉取失败返回 None（与"拉到空内容"区分，便于统计失败源）
    """
    try:
        print(f"正在拉取: {url}")
        r = session.get(url, timeout=(10, 30))
        if r.status_code == 200:
            return r.text.splitlines()
        print(f"::warning ::状态码异常 [{r.status_code}]: {url}")
    except Exception as e:
        print(f"::error ::请求失败: {url} -> {e}")
    return None

def fetch_all(session, urls):
    """
    并发拉取所有源，总耗时取决于最慢的一个而非所有源之和。
    返回与 urls 顺序一致的行列表（拉取失败为 None），保证后续解析顺序稳定。
    """
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        return list(pool.map(lambda url: fetch_ips(session, url), urls))

def apnic_to_cidrs(lines):
    """
    把 APNIC 官方 delegated 统计文件转成 CIDR 行列表（仅 CN 的 allocated/assigned 记录）。
    格式：apnic|CN|ipv4|起始IP|地址数|日期|状态 / apnic|CN|ipv6|起始IP|前缀长度|日期|状态
    IPv4 的「地址数」先换算成起止范围再切分 CIDR；IPv6 的数值直接是前缀长度。
    版本行、汇总行（国家为 *）和非 CN 记录自动跳过。
    """
    cidrs = []
    for line in lines:
        parts = line.strip().split("|")
        if len(parts) < 7 or parts[0] != "apnic" or parts[1] != "CN":
            continue
        typ, start, value, status = parts[2], parts[3], parts[4], parts[6]
        if status not in ("allocated", "assigned"):
            continue
        try:
            if typ == "ipv4":
                first = ipaddress.IPv4Address(start)
                last = ipaddress.IPv4Address(int(first) + int(value) - 1)
                cidrs.extend(str(n) for n in ipaddress.summarize_address_range(first, last))
            elif typ == "ipv6":
                cidrs.append(str(ipaddress.IPv6Network(f"{start}/{value}", strict=False)))
        except ValueError:
            continue
    return cidrs

def parse_cidr(text):
    """
    解析单行 CIDR，返回规范网段的 netaddr IPNetwork；无法解析返回 None。
    注意：netaddr 的 IPNetwork 不校验主机位（1.2.3.4/24 会原样接受），
    因此这里统一用 ipaddress 非严格模式掩码到网段，杜绝畸形条目流入输出；
    netaddr 解析失败时再用 ipaddress 兜底，兼容个别源的特殊写法。
    """
    clean_ip = text.split('#')[0].strip()
    try:
        net = IPNetwork(clean_ip)
        return IPNetwork(str(ipaddress.ip_network(str(net), strict=False)))
    except (AddrFormatError, ValueError):
        pass
    try:
        return IPNetwork(str(ipaddress.ip_network(clean_ip, strict=False)))
    except ValueError:
        return None

def parse_lines(lines):
    """解析行列表并按版本分组，返回 (IPv4 集合, IPv6 集合, 成功条数, 丢弃条数)"""
    v4, v6 = set(), set()
    count = dropped = 0
    for line in lines:
        line = line.strip()
        if not line or line.startswith(("#", ";", "//")):
            continue
        net = parse_cidr(line)
        if net is None:
            dropped += 1
            continue
        if net.version == 4:
            v4.add(net)
        elif net.version == 6:
            v6.add(net)
        count += 1
    return v4, v6, count, dropped

def fetch_blacklist(session):
    """
    拉取黑名单源（可选功能，BLACKLIST_FILE 不存在则视为未启用）。
    返回 (IPv4 集合, IPv6 集合)；单个源失效仅告警并用剩余源继续，
    全部失效时返回空集合（由调用方决定跳过剔除）。
    """
    v4, v6 = set(), set()
    with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
        urls = [line.strip() for line in f if line.strip() and not line.startswith("#")]
    for url in urls:
        lines = fetch_ips(session, url)
        if lines is None:
            print(f"::warning ::黑名单源拉取失败，仅用其余黑名单源剔除: {url}")
            continue
        s4, s6, count, dropped = parse_lines(lines)
        if count == 0:
            print(f"::warning ::黑名单源 0 条有效数据，仅用其余黑名单源剔除: {url}")
            continue
        v4 |= s4
        v6 |= s6
        print(f"  -> 黑名单解析 {count} 条: {url}")
    return v4, v6

def count_existing(path):
    """统计已有结果文件的条目数（跳过注释与空行），文件不存在返回 None"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip() and not line.startswith("#"))
    except OSError:
        return None

def write_list(path, header, networks):
    """
    写入结果文件；数据体与已有文件一致时保留原文件不动（连时间戳也不刷新），
    避免数据零变化的日期产生无意义提交。返回是否有写入。
    """
    body = "\n".join(str(n) for n in networks) + "\n"
    try:
        with open(path, "r", encoding="utf-8") as f:
            old_lines = [l for l in f.read().splitlines(keepends=True) if not l.startswith("#")]
        if "".join(old_lines) == body:
            return False
    except OSError:
        pass
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(header)
        f.write(body)
    return True

def main():
    session = build_session()
    v4_set = set()
    v6_set = set()
    now_str = get_beijing_time()

    # 1. 读取源文件
    if not os.path.exists(SOURCE_FILE):
        print(f"::error ::找不到源文件: {SOURCE_FILE}")
        sys.exit(1)

    with open(SOURCE_FILE, "r", encoding="utf-8") as f:
        urls = [line.strip() for line in f if line.strip() and not line.startswith("#")]

    # 2. 并发拉取，再按源文件顺序逐个解析统计
    failed_sources = []
    for url, lines in zip(urls, fetch_all(session, urls)):
        if lines is None:
            failed_sources.append(url)
            print(f"  -> 拉取失败（已自动重试），跳过: {url}")
            continue
        if "delegated-apnic" in url:
            # APNIC 官方委派文件不是 CIDR 格式，先转换成 CIDR 行再走统一解析
            lines = apnic_to_cidrs(lines)
        s4, s6, count, dropped = parse_lines(lines)
        v4_set |= s4
        v6_set |= s6
        print(f"  -> 成功解析 {count} 条: {url}" + (f"，丢弃 {dropped} 条无法解析" if dropped else ""))
        if count == 0:
            # 拉到了内容但一条都没解析出来，同样按失败源记录
            failed_sources.append(url)

    # 3. 0 误伤逻辑合并 (netaddr 自动处理包含和连续段)
    v4_merged = cidr_merge(list(v4_set))
    v6_merged = cidr_merge(list(v6_set))

    # 3.5 黑名单剔除（可选）：从聚合结果中减去黑名单网段，差集仍是最简 CIDR 形式
    blacklist_enabled = os.path.exists(BLACKLIST_FILE)
    if blacklist_enabled:
        bl_v4, bl_v6 = fetch_blacklist(session)
        if bl_v4 or bl_v6:
            before = len(v4_merged) + len(v6_merged)
            v4_merged = list((IPSet(v4_merged) - IPSet(bl_v4)).iter_cidrs())
            v6_merged = list((IPSet(v6_merged) - IPSet(bl_v6)).iter_cidrs())
            print(f"黑名单剔除完成: {before} 条 -> {len(v4_merged) + len(v6_merged)} 条")
        else:
            print("::warning ::黑名单源全部失效，本次构建不做剔除")

    # 4. 防呆校验：任何异常都直接中止，绝不写文件、绝不提交，保留线上旧列表
    if not v4_merged or not v6_merged:
        print(f"::error ::聚合结果为空（IPv4={len(v4_merged)} IPv6={len(v6_merged)}），疑似全部源失效，终止构建")
        sys.exit(1)

    if len(v4_merged) < MIN_V4_COUNT or len(v6_merged) < MIN_V6_COUNT:
        print(f"::error ::聚合条数低于安全阈值（IPv4={len(v4_merged)}/{MIN_V4_COUNT} "
              f"IPv6={len(v6_merged)}/{MIN_V6_COUNT}），终止构建")
        sys.exit(1)

    prev_v4 = count_existing(OUT_V4)
    prev_v6 = count_existing(OUT_V6)
    for name, old, cur in (("IPv4", prev_v4, len(v4_merged)), ("IPv6", prev_v6, len(v6_merged))):
        if old and cur < old * (1 - MAX_SHRINK_RATIO):
            print(f"::error ::{name} 条数从 {old} 缩水到 {cur}（超过 {MAX_SHRINK_RATIO:.0%}），"
                  f"疑似源大面积失效，终止构建")
            sys.exit(1)

    if failed_sources:
        print(f"::error ::本次有 {len(failed_sources)}/{len(urls)} 个源未贡献数据: {failed_sources}")

    # 5. 写入结果 (带时间戳注释)
    written = []
    if write_list(OUT_V4, f"# CN IPv4 List | Last Update: {now_str} (UTC+8)\n", v4_merged):
        written.append(OUT_V4)
    if write_list(OUT_V6, f"# CN IPv6 List | Last Update: {now_str} (UTC+8)\n", v6_merged):
        written.append(OUT_V6)
    if write_list(OUT_ALL, f"# CN All IP List | Last Update: {now_str} (UTC+8)\n",
                  list(v4_merged) + list(v6_merged)):
        written.append(OUT_ALL)

    # 6. 打印统计摘要
    print("\n" + "=" * 40)
    print(f"运行时间: {now_str}")
    print(f"聚合后 IPv4 条数: {len(v4_merged)}")
    print(f"聚合后 IPv6 条数: {len(v6_merged)}")
    print(f"总计规则条数: {len(v4_merged) + len(v6_merged)}")
    if failed_sources:
        print(f"异常源数量: {len(failed_sources)}/{len(urls)}（见上方 ::error 标注）")
    if written:
        print(f"本次更新文件: {', '.join(written)}")
    else:
        print("数据无变化，所有文件保持原样（不产生新提交）")
    print("=" * 40)
    print("::notice ::构建完成。")

if __name__ == "__main__":
    main()
