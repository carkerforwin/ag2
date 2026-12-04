"""把 IP 翻成省市 —— 给设备连接监视器用。

数据源是 DB-IP Lite City（mmdb），获取方式见 tools/fetch_geoip.py。它和 MaxMind
同构，所以 maxminddb 直接能读。

为什么省市要自己翻中文
----------------------
DB-IP 只在 **country** 这一层带 zh-CN，实测三个层级的 names 键：

    country.names      ['de','en','es','fa','fr','ja','ko','pt-BR','ru','zh-CN']
    subdivisions[0]    ['en']
    city.names         ['en']

所以「中国」查出来是中文，而「Jiangsu / Nanjing」是英文。下面的 _REGION / _CITY
两张表把它们补上。**查不到就原样显示英文** —— 猜一个错的省比显示英文更糟，
用户拿着错地址去排查会走偏。

库进不来时 lookup() 返回 None，调用方按「未知」处理，不影响页面其它列。
"""
import os
import threading

# ★ 2026-11-30：目录锚点（迁移 Linux 用）；Windows 下解析结果与原绝对路径一致。
HERE = os.path.dirname(os.path.abspath(__file__))

DB_PATH = os.environ.get("AG2_GEOIP_DB",
                         os.path.join(HERE, "geoip", "dbip-city-lite.mmdb"))

_reader = None
_lock = threading.Lock()
_cache = {}
_MISS = object()


# 中国的省级行政区。DB-IP 的 subdivisions 用英文名或拼音，两种都列上。
_REGION = {
    "beijing": "北京", "tianjin": "天津", "hebei": "河北", "shanxi": "山西",
    "inner mongolia": "内蒙古", "neimenggu": "内蒙古",
    "liaoning": "辽宁", "jilin": "吉林", "heilongjiang": "黑龙江",
    "shanghai": "上海", "jiangsu": "江苏", "zhejiang": "浙江", "anhui": "安徽",
    "fujian": "福建", "jiangxi": "江西", "shandong": "山东", "henan": "河南",
    "hubei": "湖北", "hunan": "湖南", "guangdong": "广东", "guangxi": "广西",
    "hainan": "海南", "chongqing": "重庆", "sichuan": "四川", "guizhou": "贵州",
    "yunnan": "云南", "tibet": "西藏", "xizang": "西藏", "shaanxi": "陕西",
    "gansu": "甘肃", "qinghai": "青海", "ningxia": "宁夏", "xinjiang": "新疆",
    "taiwan": "台湾", "hong kong": "香港", "macau": "澳门", "macao": "澳门",
}

# 常见城市。不求全，只求常见的别显示成拼音 —— 查不到就保留原文。
_CITY = {
    "beijing": "北京", "shanghai": "上海", "tianjin": "天津", "chongqing": "重庆",
    "guangzhou": "广州", "shenzhen": "深圳", "dongguan": "东莞", "foshan": "佛山",
    "hangzhou": "杭州", "ningbo": "宁波", "wenzhou": "温州", "jinhua": "金华",
    "nanjing": "南京", "suzhou": "苏州", "wuxi": "无锡", "changzhou": "常州",
    "xuzhou": "徐州", "nantong": "南通", "yangzhou": "扬州", "yaohua": "雨花台",
    "jinan": "济南", "qingdao": "青岛", "yantai": "烟台", "weifang": "潍坊",
    "zhengzhou": "郑州", "luoyang": "洛阳", "wuhan": "武汉", "yichang": "宜昌",
    "changsha": "长沙", "nanchang": "南昌", "hefei": "合肥", "fuzhou": "福州",
    "xiamen": "厦门", "quanzhou": "泉州", "chengdu": "成都", "mianyang": "绵阳",
    "xian": "西安", "lanzhou": "兰州", "xining": "西宁", "yinchuan": "银川",
    "urumqi": "乌鲁木齐", "harbin": "哈尔滨", "changchun": "长春", "shenyang": "沈阳",
    "dalian": "大连", "shijiazhuang": "石家庄", "taiyuan": "太原",
    "guiyang": "贵阳", "kunming": "昆明", "nanning": "南宁", "haikou": "海口",
    "sanya": "三亚", "hohhot": "呼和浩特", "lhasa": "拉萨",
    # 港澳台
    "central and western": "中西区", "wan chai": "湾仔", "eastern": "东区",
    "southern": "南区", "yau tsim mong": "油尖旺", "sham shui po": "深水埗",
    "kowloon city": "九龙城", "wong tai sin": "黄大仙", "kwun tong": "观塘",
    "kwai tsing": "葵青", "tsuen wan": "荃湾", "tuen mun": "屯门",
    "yuen long": "元朗", "north": "北区", "tai po": "大埔", "sha tin": "沙田",
    "sai kung": "西贡", "islands": "离岛",
    "taipei": "台北", "new taipei": "新北", "taichung": "台中",
    "kaohsiung": "高雄", "tainan": "台南", "taoyuan": "桃园",
    "sheung wan": "上环",
    # DB-IP 对上海的区会写成 "Yangpu (Yangpu Qu)" 这种「英文 (拼音 Qu)」格式，
    # 括号版和裸版都要收，否则整串匹配不上就漏翻。
    "yangpu (yangpu qu)": "杨浦区", "yangpu": "杨浦区",
    "pudong (pudong xinqu)": "浦东新区", "pudong": "浦东新区",
    "huangpu": "黄浦区", "xuhui": "徐汇区", "changning": "长宁区",
    "jingan": "静安区", "putuo": "普陀区", "hongkou": "虹口区",
    "minhang": "闵行区", "baoshan": "宝山区", "jiading": "嘉定区",
    "jinshan": "金山区", "songjiang": "松江区", "qingpu": "青浦区",
    "fengxian": "奉贤区", "chongming": "崇明区",
    "chaoyang": "朝阳区", "haidian": "海淀区", "fengtai": "丰台区",
    "tongzhou": "通州区", "changping": "昌平区", "daxing": "大兴区",
    "shunyi": "顺义区",
    # 周边常见的几个，方便看清"这是谁"
    "bangkok": "曼谷", "surat thani": "素叻他尼", "pathum thani": "巴吞他尼",
    "bang kadi": "邦卡迪", "nonthaburi": "暖武里", "chiang mai": "清迈",
    "seoul": "首尔", "tokyo": "东京", "osaka": "大阪", "singapore": "新加坡",
}


_db_mtime = None


def _db():
    """懒加载 mmdb。121 MB，用 mmap 打开，不占常驻内存。

    每次调用都 stat 一下文件 mtime —— 库换了就重开，不用重启服务端。
    tools/fetch_geoip.py 是按月自动刷新的（计划任务），如果这里不认新文件，
    那次刷新要等到下次重启才生效，等于白挂。stat 的开销在 GeoIP 查询面前
    可以忽略，而且 lookup() 有结果缓存，不是每个请求都走到这里。
    """
    global _reader, _db_mtime
    try:
        mt = os.path.getmtime(DB_PATH)
    except OSError:
        mt = None

    if _reader is not None and _reader is not _MISS and mt == _db_mtime:
        return _reader

    with _lock:
        if _reader is None or _reader is _MISS or mt != _db_mtime:
            if _reader is not None and _reader is not _MISS:
                try:
                    _reader.close()
                except Exception:
                    pass
            try:
                import maxminddb
                _reader = maxminddb.open_database(DB_PATH)
                _db_mtime = mt
                _cache.clear()          # 旧库的结果不能留着
                print("[geoip] 已加载 %s (mtime=%s)" % (DB_PATH, mt), flush=True)
            except Exception as exc:
                print("[geoip] 库不可用（%r），实际地址一栏将显示为空" % (exc,),
                      flush=True)
                _reader = _MISS
    return _reader


def _zh(name: str) -> str:
    if not name:
        return ""
    low = name.strip().lower()
    return _REGION.get(low) or _CITY.get(low) or name.strip()


def lookup(ip: str) -> dict:
    """一个 IP 的地理信息。查不到或库不可用时返回空 dict。

    返回键：country / region / city / text
        text 是拼好的一句话：「江苏 南京 · 中国」，直接往表格里放。
    """
    if not ip:
        return {}
    hit = _cache.get(ip)
    if hit is not None:
        return hit

    out = {}
    db = _db()
    if db is not _MISS:
        try:
            rec = db.get(ip) or {}
        except Exception:
            rec = {}
        country = (rec.get("country") or {}).get("names", {})
        subs = rec.get("subdivisions") or []
        sub = subs[0].get("names", {}) if subs else {}
        city = (rec.get("city") or {}).get("names", {})

        cn = country.get("zh-CN") or country.get("en") or ""
        rg = _zh(sub.get("en") or sub.get("zh-CN") or "")
        ct = _zh(city.get("en") or city.get("zh-CN") or "")

        # 省和市同名时（上海/上海）去掉重复
        bits = [b for i, b in enumerate((rg, ct)) if b and b not in (rg, ct)[:i]]
        place = " ".join(bits)
        if cn:
            # 省名和国家名相同时别再缀一遍 —— 否则台北会写成「台湾 台北 · 台湾」。
            # 港澳台在 DB-IP 里就是国家级条目，这是常态不是异常。
            tail = "" if cn in bits else " · " + cn
            out = {"country": cn, "region": rg, "city": ct,
                   "text": (place + tail) if place else cn}
        elif place:
            out = {"country": "", "region": rg, "city": ct, "text": place}

    # 缓存连「查不到」也存，省得同一个地址反复开库
    _cache[ip] = out
    return out


def available() -> bool:
    return _db() is not _MISS
