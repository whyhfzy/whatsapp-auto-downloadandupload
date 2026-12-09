#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
监测 Uptodown 上 WhatsApp 的版本更新。
逻辑：
1. 访问搜索页，找到 WhatsApp 的详情页链接（详情页比搜索页结构更稳定）
2. 从详情页提取当前版本号
3. 和上次记录的版本号（存在 last_version.json 里）对比
4. 如果不同：
   a. 用 Playwright 模拟浏览器，从下载页拿到真实 APK 文件，存为 whatsapp.apk
   b. 删除 R2 里旧的 whatsapp.apk
   c. 把新版 whatsapp.apk 上传到 R2（同名）
   d. 通过 Server酱 / Telegram 发送通知（下载地址不变）
   e. 更新记录

注意：文件名固定为 whatsapp.apk，因为公开分享链接已经发布到别的网站，
不能改名。R2 里的对象始终只有一个，上传即同名覆盖。
"""

import json
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup

SEARCH_URL = "https://cn.uptodown.com/android/search?query=whatsapp"
STATE_FILE = "last_version.json"
DOWNLOAD_DIR = "downloads"
APK_FILENAME = "whatsapp.apk"  # 固定名，公开分享链接就指这个文件
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


def get_whatsapp_detail_url():
    """在搜索结果页中找到 WhatsApp 详情页的链接"""
    resp = requests.get(SEARCH_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    candidates = soup.select("a[href*='uptodown.com']")
    scored = []
    for a in candidates:
        href = a.get("href", "")
        if not href:
            continue
        # 详情页链接通常形如 https://whatsapp.en.uptodown.com/android
        # 或 https://cn.uptodown.com/android/whatsapp
        if re.search(r"whatsapp[\w\-\.]*uptodown\.com", href) or re.search(
            r"/android/whatsapp(?:-messenger)?/?$", href
        ):
            scored.append(href)

    if scored:
        # 去重，取第一个
        return scored[0]

    raise RuntimeError(
        "未能在搜索结果中找到 WhatsApp 的详情页链接，"
        "页面结构可能已发生变化，需要人工检查一次搜索页 HTML。"
    )


def get_version_from_detail(url):
    """从详情页提取版本号"""
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    version_tag = soup.select_one("div.version") or soup.select_one("span.version")
    if version_tag and version_tag.get_text(strip=True):
        return version_tag.get_text(strip=True), url

    text = soup.get_text(" ", strip=True)
    m = re.search(r"(\d+\.\d+(?:\.\d+){1,3})", text)
    if m:
        return m.group(1), url

    raise RuntimeError(
        "未能在详情页提取版本号，页面结构可能已发生变化，"
        "需要人工检查一次详情页 HTML。"
    )


def load_last_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {}
    return {}


def save_state(data):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def download_apk(detail_url):
    """
    用 Playwright 下载真实 APK，存为 whatsapp.apk（文件名固定，不用改名）。
    Uptodown 现在的流程（2026-12-09 实测）：
    - 旧的 /download 地址已 301 跳回详情页，不能再用；
    - 真正的下载页是详情页地址 + /dw；
    - 下载页上有 #detail-download-button（JS 渲染，点它会先过
      Turnstile 验证、再调 /ajax/app/.../download-url 取下载地址，
      然后触发 dw.uptodown.com 的文件下载）。
    """
    from patchright.sync_api import sync_playwright

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    file_path = os.path.join(DOWNLOAD_DIR, APK_FILENAME)
    if os.path.exists(file_path):
        os.remove(file_path)
    download_page_url = detail_url.rstrip("/") + "/dw"

    # 代理（可选）：GitHub Actions 的机房 IP + 无头浏览器容易被 Uptodown
    # 认成机器人，点下载后迟迟不启动。走住宅代理可大幅降低被拦截概率。
    # 在仓库 Secrets 里配 PROXY_SERVER / PROXY_USERNAME / PROXY_PASSWORD，
    # 不配则直连（保持原行为）。
    proxy = None
    proxy_server = os.environ.get("PROXY_SERVER")
    if proxy_server:
        proxy = {"server": proxy_server}
        proxy_user = os.environ.get("PROXY_USERNAME")
        proxy_pass = os.environ.get("PROXY_PASSWORD")
        if proxy_user:
            proxy["username"] = proxy_user
        if proxy_pass:
            proxy["password"] = proxy_pass

    # 有界面模式（可选）：无头浏览器即使走了住宅代理，仍可能被
    # Turnstile 认出。设 HEADLESS=0 时用有界面模式启动，须配合
    # xvfb-run（GitHub ubuntu 镜像自带）；默认仍为无头。
    headless = os.environ.get("HEADLESS", "1") not in ("0", "false", "False")

    with sync_playwright() as p:
        launch_kwargs = {"headless": headless}
        if proxy:
            launch_kwargs["proxy"] = proxy
            print(f"浏览器代理: {proxy['server']}")
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"], accept_downloads=True
        )
        page = context.new_page()
        page.goto(download_page_url, timeout=60000, wait_until="domcontentloaded")

        # 下载按钮由 JS 渲染，倒计时结束前可能是 disabled，先等它可用。
        # 不再用“含下载文案的链接”做兜底：上次兜底误点了导航栏里
        # 指向 marketplace 的链接，导致点击超时。
        try:
            page.wait_for_selector(
                "#detail-download-button:not([disabled])",
                state="visible",
                timeout=60000,
            )
        except Exception:
            browser.close()
            raise RuntimeError(
                "下载按钮 #detail-download-button 在 60 秒内未出现，"
                "下载页结构可能已发生变化。"
            )
        button = page.locator("#detail-download-button")
        button.scroll_into_view_if_needed()

        # 点按钮后会过 Turnstile 验证再取下载地址，然后在当前页触发下载
        try:
            with page.expect_download(timeout=180000) as download_info:
                button.click()
            download = download_info.value
            download.save_as(file_path)
        except Exception as e:
            # 失败时留现场：截图 + 页面 HTML + 是否有 Turnstile iframe，
            # 供 Actions artifacts 里查看到底卡在哪一步。
            try:
                page.screenshot(path="download-failure.png")
                with open("download-failure.html", "w", encoding="utf-8") as f:
                    f.write(page.content())
                turnstile = any(
                    "challenges.cloudflare.com" in (fr.url or "")
                    for fr in page.frames
                )
                print(f"诊断：Turnstile iframe 是否存在: {turnstile}")
                print(f"诊断：当前页面标题: {page.title()}")
            except Exception as diag_e:
                print(f"诊断信息收集失败: {diag_e}")
            raise RuntimeError(
                "点击下载按钮后 180 秒内未开始下载，"
                "可能是 Turnstile 验证未通过或下载页结构已变。"
                f"原始错误：{e}"
            )
        finally:
            browser.close()

    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
        raise RuntimeError("APK 下载失败或文件为空，下载页结构可能已发生变化。")

    return file_path


def get_r2_client():
    """建一个 R2（S3 兼容）客户端，供上传、删除共用"""
    import boto3
    from botocore.config import Config

    account_id = os.environ["R2_ACCOUNT_ID"]
    access_key = os.environ["R2_ACCESS_KEY_ID"]
    secret_key = os.environ["R2_SECRET_ACCESS_KEY"]

    endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )


def r2_bucket():
    return os.environ["R2_BUCKET_NAME"]


def upload_to_r2(file_path, object_key, retries=3):
    """
    上传到 Cloudflare R2（S3 兼容协议），同名覆盖。
    上传失败会重试几次：旧版已经删了，上传失败会让公开链接 404，
    所以这里多试几次再认输。
    """
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            s3 = get_r2_client()
            s3.upload_file(
                file_path,
                r2_bucket(),
                object_key,
                ExtraArgs={"ContentType": "application/vnd.android.package-archive"},
            )
            break
        except Exception as e:
            last_exc = e
            print(f"上传 R2 失败（第 {attempt}/{retries} 次）: {e}")
            if attempt < retries:
                time.sleep(10)
    else:
        raise RuntimeError(f"上传 R2 多次重试后仍失败: {last_exc}")

    public_base = os.environ.get("R2_PUBLIC_URL")
    if public_base:
        return public_base.rstrip("/") + "/" + object_key
    return None


def delete_from_r2(object_key):
    """删除 R2 里的单个对象（不存在也不报错，S3 删除是幂等的）"""
    s3 = get_r2_client()
    s3.delete_object(Bucket=r2_bucket(), Key=object_key)
    print(f"已删除 R2 旧版本: {object_key}")


def send_serverchan(title, content):
    key = os.environ.get("SERVERCHAN_KEY")
    if not key:
        return
    url = f"https://sctapi.ftqq.com/{key}.send"
    try:
        r = requests.post(url, data={"title": title, "desp": content}, timeout=15)
        print(f"Server酱推送结果: {r.status_code}")
    except Exception as e:
        print(f"Server酱推送失败: {e}")


def send_telegram(title, content):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    text = f"*{title}*\n{content}"
    try:
        r = requests.post(
            url,
            data={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
            timeout=15,
        )
        print(f"Telegram推送结果: {r.status_code}")
    except Exception as e:
        print(f"Telegram推送失败: {e}")


def main():
    try:
        detail_url = get_whatsapp_detail_url()
        version, final_url = get_version_from_detail(detail_url)
    except Exception as e:
        print(f"抓取失败: {e}")
        sys.exit(1)

    state = load_last_state()
    last_version = state.get("version")

    print(f"当前检测到版本: {version}（上次记录: {last_version}）")

    if last_version is None:
        save_state({"version": version, "url": final_url})
        print("首次运行，已记录版本号，不发送通知，不下载。")
        return

    if version == last_version:
        print("版本未变化，无需通知。")
        return

    # 1. 先下载新版 APK（文件名就是 whatsapp.apk，不用改名）
    #    下载完成之前 R2 里还是旧版，公开链接正常可用。
    print("检测到新版本，开始下载 APK ...")
    try:
        apk_path = download_apk(final_url)
        print(f"下载完成: {apk_path}")
    except Exception as e:
        print(f"下载 APK 失败: {e}")
        title = "WhatsApp 有新版本（自动下载失败，需手动处理）"
        content = (
            f"新版本：{version}\n旧版本：{last_version}\n\n"
            f"自动下载出错：{e}\n\n"
            f"详情页：{final_url}"
        )
        send_serverchan(title, content)
        send_telegram(title, content)
        sys.exit(1)

    # 2. 删除 R2 里的旧版 whatsapp.apk
    #    下载已完成才删：公开链接只断开删除到上传成功之间的几秒，
    #    而不是下载全程的几分钟。
    print("开始删除 R2 里的旧版本 ...")
    try:
        delete_from_r2(APK_FILENAME)
    except Exception as e:
        # 删失败也继续：下一步同名上传会直接覆盖旧版，最终状态一样
        print(f"删除旧版本失败（继续上传覆盖）: {e}")

    # 3. 上传新版到 R2（同名 whatsapp.apk，公开链接不变）
    print("开始上传到 Cloudflare R2 ...")
    try:
        public_url = upload_to_r2(apk_path, APK_FILENAME)
        print(f"上传完成。公开访问地址: {public_url or '(未配置 R2_PUBLIC_URL，仅上传到桶内)'}")
    except Exception as e:
        print(f"上传到 R2 失败: {e}")
        title = "WhatsApp 有新版本（旧版已删但上传 R2 失败，公开链接暂时失效）"
        content = (
            f"新版本：{version}\n旧版本：{last_version}\n\n"
            f"上传 R2 出错：{e}\n\n"
            f"详情页：{final_url}"
        )
        send_serverchan(title, content)
        send_telegram(title, content)
        sys.exit(1)

    # 4. 发通知（下载地址固定不变）
    title = "WhatsApp 有新版本啦"
    content = (
        f"检测到 WhatsApp 版本更新\n\n"
        f"旧版本：{last_version}\n"
        f"新版本：{version}\n\n"
        f"详情页：{final_url}\n"
    )
    if public_url:
        content += f"下载地址：{public_url}"

    send_serverchan(title, content)
    send_telegram(title, content)
    save_state({"version": version, "url": final_url})
    print("全部流程完成，通知已发送。")


if __name__ == "__main__":
    main()
