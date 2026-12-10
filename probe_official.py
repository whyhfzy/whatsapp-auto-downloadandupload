#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
探测：WhatsApp 官网直链能不能走住宅代理下载（一次性探针，不改任何状态）。
背景：APKMirror 在 GitHub Actions 里被 Cloudflare 检查卡住（Run #7/#8 均
4 分钟失败），用户提议换官网直链。本探针只回答一个问题：走仓库 Secrets
里的住宅代理，能不能从官网拿到 APK。

官网直链：https://www.whatsapp.com/android/current/WhatsApp.apk
（机房 IP 直接 curl 会返回 400，见 2026-12-10 实测；本探针走住宅代理再试）

测三项（按由简到繁）：
  A. requests HEAD：只取响应头，看状态码与 Content-Length/ETag/Last-Modified。
     200/206 且 Content-Type 是安装包 → 简单 HTTP 路径可用。
  B. requests Range GET（前 1MB）：确认真的能拉到文件体，不只是响应头通。
  C. patchright 浏览器打开直链：若 A/B 因非浏览器 TLS 指纹被挡，
     浏览器仍可能通过；同时打开 /download 页看是否加载、是否显示版本号。

不碰 R2、不改 last_version.json、不发任何通知。只打印结论。
退出码：0 = 官网可用（任一路径拿到 APK 响应）；1 = 均不可用。
"""

import os
import re
import sys
import time
from urllib.parse import quote

import requests

APK_URL = "https://www.whatsapp.com/android/current/WhatsApp.apk"
DOWNLOAD_PAGE = "https://www.whatsapp.com/download"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


def build_requests_proxies():
    """从环境变量拼 requests 用的代理（含认证，须 URL 编码防特殊字符）。"""
    server = os.environ.get("PROXY_SERVER")
    if not server:
        return None
    user = os.environ.get("PROXY_USERNAME") or ""
    pw = os.environ.get("PROXY_PASSWORD") or ""
    if user:
        # server 形如 http://host:port，插入 user:pass@
        scheme, rest = server.split("://", 1)
        auth = f"{quote(user)}:{quote(pw)}@"
        proxy_url = f"{scheme}://{auth}{rest}"
    else:
        proxy_url = server
    return {"http": proxy_url, "https": proxy_url}


def log(msg):
    print(msg, flush=True)


def test_head(proxies):
    """A. HEAD 取响应头。"""
    log("[A] requests HEAD " + APK_URL)
    try:
        r = requests.head(APK_URL, headers=HEADERS, proxies=proxies,
                          timeout=30, allow_redirects=True)
        log(f"[A] 状态码: {r.status_code}，最终 URL: {r.url}")
        for k in ("Content-Type", "Content-Length", "ETag",
                  "Last-Modified", "Content-Disposition"):
            if k in r.headers:
                log(f"[A] {k}: {r.headers[k]}")
        ok = r.status_code in (200, 206) and (
            "android" in r.headers.get("Content-Type", "").lower()
            or "octet-stream" in r.headers.get("Content-Type", "").lower()
            or r.headers.get("Content-Length", "0").isdigit()
            and int(r.headers.get("Content-Length", "0")) > 50_000_000
        )
        log(f"[A] 结论: {'可用' if ok else '不可用'}")
        return ok
    except Exception as e:
        log(f"[A] 请求异常: {e}")
        return False


def test_range_get(proxies):
    """B. Range GET 前 1MB，确认能拉到文件体。"""
    log("[B] requests Range GET 前 1MB")
    try:
        r = requests.get(
            APK_URL, headers={**HEADERS, "Range": "bytes=0-1048575"},
            proxies=proxies, timeout=60, allow_redirects=True)
        log(f"[B] 状态码: {r.status_code}，拿到字节数: {len(r.content)}")
        log(f"[B] Content-Type: {r.headers.get('Content-Type')}")
        log(f"[B] Content-Range: {r.headers.get('Content-Range')}")
        ok = r.status_code in (200, 206) and len(r.content) > 500_000
        log(f"[B] 结论: {'可用' if ok else '不可用'}")
        return ok
    except Exception as e:
        log(f"[B] 请求异常: {e}")
        return False


def test_browser():
    """C. patchright 浏览器打开直链与下载页（与主脚本同一代理配置）。
    注意：直链返回的是安装包下载，浏览器会触发下载而非加载页面，
    必须用 page.expect_download() 包住 goto 来捕获，否则 goto 会抛
    "Download is starting" 异常——那其实是下载已开始的信号，不是失败。
    """
    log("[C] patchright 浏览器打开官网直链与下载页")
    proxy_server = os.environ.get("PROXY_SERVER")
    proxy = None
    if proxy_server:
        proxy = {"server": proxy_server}
        if os.environ.get("PROXY_USERNAME"):
            proxy["username"] = os.environ["PROXY_USERNAME"]
        if os.environ.get("PROXY_PASSWORD"):
            proxy["password"] = os.environ["PROXY_PASSWORD"]
    headless = os.environ.get("HEADLESS", "1") not in ("0", "false", "False")
    from patchright.sync_api import sync_playwright

    ok_apk = False
    ok_page = False
    with sync_playwright() as p:
        kw = {"headless": headless}
        if proxy:
            kw["proxy"] = proxy
            log(f"[C] 浏览器代理: {proxy['server']}")
        browser = p.chromium.launch(**kw)
        ctx = browser.new_context(user_agent=HEADERS["User-Agent"],
                                  accept_downloads=True)
        page = ctx.new_page()
        try:
            # 直链：用 expect_download 捕获下载。goto 会因下载开始而抛
            # "Download is starting"，必须在 with 块内就地接住该异常，
            # 否则异常越过 with 块、dl_info.value 读不到，下载对象被丢弃
            #（Run #2 就是这么丢的）。接住后 with 块正常退出，
            # 再读 dl_info.value 拿下载对象。
            dl = None
            try:
                with page.expect_download(timeout=300000) as dl_info:
                    try:
                        page.goto(APK_URL, timeout=90000)
                    except Exception as e:
                        log(f"[C] goto 抛错（下载开始的信号）: {e}")
                dl = dl_info.value
            except Exception as e:
                log(f"[C] 捕获下载失败: {e}")
            if dl is not None:
                log(f"[C] 下载已触发，文件名: {dl.suggested_filename}，"
                    f"来源: {dl.url[:120]}")
                tmp_path = "probe_official.apk"
                dl.save_as(tmp_path)
                size_mb = os.path.getsize(tmp_path) / 1024 / 1024
                log(f"[C] 下载完成: {tmp_path}（{size_mb:.2f} MB）")
                ok_apk = size_mb > 50
                # 尝试从 APK 里读版本号（zip 里的 AndroidManifest.xml 文本池）
                ver = read_apk_version(tmp_path)
                log(f"[C] APK 内版本号: {ver if ver else '未能读出'}")
            else:
                log("[C] 未捕获到下载对象")
            # 下载页：是否加载、是否显示版本号
            try:
                resp = page.goto(DOWNLOAD_PAGE, timeout=90000,
                                 wait_until="domcontentloaded")
                page.wait_for_timeout(5000)
                st = resp.status if resp else None
                text = page.content()
                vers = sorted(set(re.findall(r"2\.\d+\.\d+(?:\.\d+)?", text)))
                log(f"[C] 下载页响应: status={st} 标题={page.title()!r}")
                log(f"[C] 页面内版本号: {vers[:5] if vers else '未找到'}")
                ok_page = st == 200 and "whatsapp" in (page.title() or "").lower()
            except Exception as e:
                log(f"[C] 下载页打开异常: {e}")
        finally:
            browser.close()
    log(f"[C] 结论: 直链{'可用' if ok_apk else '不可用'}，"
        f"下载页{'可加载' if ok_page else '不可加载'}")
    return ok_apk, ok_page


def read_apk_version(apk_path):
    """从 APK 的 AndroidManifest.xml 文本池里找 versionName。
    二进制 XML 的字符串池默认是 UTF-16LE 编码，ASCII 正则直接搜原始字
    节永远匹配不到（字符间夹着 \\x00），须先按 UTF-16LE 解码再找；
    再试 UTF-8 与原始字节 ASCII 作兜底。
    """
    try:
        import zipfile
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("AndroidManifest.xml")
        candidates = set()
        # UTF-16LE：二进制 XML 字符串池的默认编码
        try:
            text = data.decode("utf-16-le", errors="ignore")
            candidates.update(re.findall(r"2\.\d+\.\d+(?:\.\d+)?", text))
        except Exception:
            pass
        # UTF-8：少数 APK 用 UTF-8 字符串池
        try:
            text = data.decode("utf-8", errors="ignore")
            candidates.update(re.findall(r"2\.\d+\.\d+(?:\.\d+)?", text))
        except Exception:
            pass
        # 原始字节 ASCII：兜底
        candidates.update(
            t.decode() for t in re.findall(rb"2\.\d+\.\d+(?:\.\d+)?", data)
        )
        vers = sorted(candidates)
        return vers[-1] if vers else None
    except Exception:
        return None


def main():
    t0 = time.time()
    proxies = build_requests_proxies()
    log(f"代理: {'已配置（住宅代理）' if proxies else '未配置，直连'}")
    a = test_head(proxies)
    b = test_range_get(proxies) if True else False
    c_apk, c_page = test_browser()

    log("=" * 40)
    log(f"汇总：requests HEAD={'可用' if a else '不可用'}；"
        f"Range GET={'可用' if b else '不可用'}；"
        f"浏览器直链={'可用' if c_apk else '不可用'}；"
        f"浏览器下载页={'可加载' if c_page else '不可加载'}")
    usable = a or b or c_apk
    if usable:
        log("结论：官网直链可用，可以把下载源切到官网。")
        log("注意：官网页不直接显示版本号，切过去后需用 HEAD 的 "
            "ETag/Last-Modified/Content-Length 判断文件是否变化，"
            "或下完 APK 后从文件里读 versionName。")
    else:
        log("结论：官网直链不可用（住宅代理也被挡，或需浏览器外的手段），"
            "继续用 APKMirror，等其 IP 限流冷却。")
    log(f"总耗时: {time.time() - t0:.1f} 秒")
    sys.exit(0 if usable else 1)


if __name__ == "__main__":
    main()
