#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
监测 APKMirror 上 WhatsApp 的版本更新（2026-12-09 起改用 APKMirror，
Uptodown 的无形 Turnstile 拦住了所有自动化浏览器，见下方说明）。
逻辑：
1. 用 patchright 浏览器打开 APKMirror 的 WhatsApp 应用页，
   从 "About WhatsApp X.Y.Z" 取最新稳定版
2. 和上次记录的版本号（存在 last_version.json 里）对比
3. 如果不同：
   a. 在同一浏览器会话里走 APKMirror 下载流拿到真实 APK，
      存为 whatsapp.apk
   b. 删除 R2 里旧的 whatsapp.apk
   c. 把新版 whatsapp.apk 上传到 R2（同名）
   d. 通过 Server酱 / Telegram 发送通知（下载地址不变）
   e. 更新记录

APKMirror 下载流（2026-12-09 本地实测通过）：
- 应用页：https://www.apkmirror.com/apk/whatsapp-inc/whatsapp-messenger/
  （页面过 Cloudflare 检查，须等标题不再是 "Just a moment..."）
- 版本页：应用页 + whatsapp-{版本-横线}-release/
  （如 whatsapp-2-26-48-75-release/），滚动加载后出现变体下载页链接
- 变体下载页：...-android-apk-download/（nodpi 通用单 APK，约 160MB）
- 变体页上有 DOWNLOAD APK 按钮，href 是带 key 的直链
  （.../download/?key=...&forcebaseapk=true），直接导航到该直链即触发下载；
  注意：点按钮在实测中 90 秒未触发下载，必须用直接导航。
  直链实际指向 APKMirror 的 R2 预签名地址。
- 注意：不要用页面上版本号最大的链接当最新版——2.26.49.x 这类是
  beta，稳定版以应用页 "About WhatsApp X" 为准。

注意：文件名固定为 whatsapp.apk，因为公开分享链接已经发布到别的网站，
不能改名。R2 里的对象始终只有一个，上传即同名覆盖。
"""

import json
import os
import re
import sys
import time

import requests

APKMIRROR_APP_URL = "https://www.apkmirror.com/apk/whatsapp-inc/whatsapp-messenger/"
STATE_FILE = "last_version.json"
DOWNLOAD_DIR = "downloads"
APK_FILENAME = "whatsapp.apk"  # 固定名，公开分享链接就指这个文件
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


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


def wait_for_real_page(page, timeout=60):
    """等 Cloudflare 检查通过：标题不再是 'Just a moment...'。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        title = (page.title() or "").lower()
        if "just a moment" not in title and "attention required" not in title:
            return True
        page.wait_for_timeout(3000)
    return False


def goto_with_cf_retry(page, url, tries=3, wait_each=60):
    """打开页面并等 Cloudflare 通过；卡住就刷新重试（换个新的验证）。"""
    for attempt in range(1, tries + 1):
        page.goto(url, timeout=90000, wait_until="domcontentloaded")
        if wait_for_real_page(page, wait_each):
            return
        print(f"Cloudflare 检查未通过（第 {attempt}/{tries} 次），刷新重试 ...")
        page.wait_for_timeout(2000)
    raise RuntimeError(f"打开 {url} 后 {tries} 次均未通过 Cloudflare 检查。")


def get_latest_version(page):
    """在 APKMirror 应用页取最新稳定版（About WhatsApp X）。"""
    goto_with_cf_retry(page, APKMIRROR_APP_URL)
    page.wait_for_timeout(5000)
    text = page.content()
    m = re.search(r"About WhatsApp\s+(\d+\.\d+\.\d+(?:\.\d+)?)", text)
    if not m:
        raise RuntimeError(
            "未在 APKMirror 应用页找到 'About WhatsApp X' 版本号，"
            "页面结构可能已发生变化。"
        )
    return m.group(1)


def download_apk_apkmirror(page, version):
    """
    在已打开的浏览器会话里走 APKMirror 下载流，存为 whatsapp.apk。
    返回本地文件路径。
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    file_path = os.path.join(DOWNLOAD_DIR, APK_FILENAME)
    if os.path.exists(file_path):
        os.remove(file_path)

    slug = version.replace(".", "-")
    version_url = (
        f"https://www.apkmirror.com/apk/whatsapp-inc/whatsapp-messenger/"
        f"whatsapp-{slug}-release/"
    )
    print(f"版本页: {version_url}")
    goto_with_cf_retry(page, version_url)
    page.wait_for_timeout(5000)

    # 变体链接是懒加载的，滚动几次再取
    for _ in range(6):
        page.mouse.wheel(0, 2000)
        page.wait_for_timeout(1500)
    dlinks = page.eval_on_selector_all(
        "a[href*='-android-apk-download/']",
        "els => [...new Set(els.map(e => e.getAttribute('href')))]",
    )
    dlinks = [l for l in dlinks if l and not l.endswith("#disqus_thread")]
    if not dlinks:
        raise RuntimeError("版本页滚动后仍未找到变体下载页链接，页面结构可能已变。")
    print(f"变体下载页: {len(dlinks)} 个")
    # 优先 nodpi 通用单 APK，否则取第一个
    pick = next((l for l in dlinks if "nodpi" in l.lower()), dlinks[0])
    print(f"选变体: {pick}")

    variant_url = "https://www.apkmirror.com" + pick
    goto_with_cf_retry(page, variant_url)
    page.wait_for_timeout(5000)
    print(f"变体页标题: {page.title()}")

    btn = page.query_selector("a.downloadButton")
    href = btn.get_attribute("href") if btn else None
    if not href:
        raise RuntimeError("变体页未找到 DOWNLOAD APK 按钮，页面结构可能已变。")
    download_url = "https://www.apkmirror.com" + href
    print(f"下载直链: {download_url[:120]}...")

    # 直接导航到直链触发下载（点按钮实测不触发下载）
    try:
        with page.expect_download(timeout=600000) as download_info:
            page.goto(download_url, timeout=90000)
        download = download_info.value
        print(f"下载已触发，文件名: {download.suggested_filename}")
        download.save_as(file_path)
    except Exception as e:
        raise RuntimeError(f"导航到下载直链后 10 分钟内未开始下载：{e}")

    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
        raise RuntimeError("APK 下载失败或文件为空。")
    size_mb = os.path.getsize(file_path) / 1024 / 1024
    print(f"下载完成: {file_path}（{size_mb:.2f} MB）")
    if size_mb < 50:
        raise RuntimeError(f"APK 文件过小（{size_mb:.2f} MB），可能不是完整安装包。")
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
    # 代理（可选）：GitHub Actions 的机房 IP + 自动化浏览器容易被
    # Cloudflare 认成机器人。走住宅代理可大幅降低被拦截概率。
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

    # 有界面模式（可选）：设 HEADLESS=0 时用有界面模式启动，须配合
    # xvfb-run（GitHub ubuntu 镜像自带）；默认仍为无头。
    headless = os.environ.get("HEADLESS", "1") not in ("0", "false", "False")

    from patchright.sync_api import sync_playwright

    state = load_last_state()
    last_version = state.get("version")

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
        try:
            try:
                version = get_latest_version(page)
            except Exception as e:
                print(f"抓取失败: {e}")
                # 版本检测失败也要发通知，否则静默退出、用户收不到任何提醒
                #（Run #7 就是这样丢的：Cloudflare 检查 3 次重试未过，无通知）
                title = "WhatsApp 版本检测失败（自动重试中）"
                content = (
                    f"上次记录版本：{last_version}\n\n"
                    f"检测出错：{e}\n\n"
                    f"每小时会自动再试一次；老仓库 toptizinet 的通知渠道仍在跑，"
                    f"新版本出来不会漏。详情页：{APKMIRROR_APP_URL}"
                )
                send_serverchan(title, content)
                send_telegram(title, content)
                browser.close()
                sys.exit(1)

            print(f"当前检测到版本: {version}（上次记录: {last_version}）")

            if last_version is None:
                save_state({"version": version, "url": APKMIRROR_APP_URL})
                print("首次运行，已记录版本号，不发送通知，不下载。")
                browser.close()
                return

            if version == last_version:
                print("版本未变化，无需通知。")
                browser.close()
                return

            # 1. 先下载新版 APK（文件名就是 whatsapp.apk，不用改名）
            print("检测到新版本，开始下载 APK ...")
            try:
                apk_path = download_apk_apkmirror(page, version)
            except Exception as e:
                print(f"下载 APK 失败: {e}")
                # 失败时留现场：截图 + 页面 HTML，供 Actions artifacts 查看
                try:
                    page.screenshot(path="download-failure.png")
                    with open("download-failure.html", "w", encoding="utf-8") as f:
                        f.write(page.content())
                    print(f"诊断：当前页面标题: {page.title()}")
                    print(f"诊断：当前 URL: {page.url}")
                except Exception as diag_e:
                    print(f"诊断信息收集失败: {diag_e}")
                title = "WhatsApp 有新版本（自动下载失败，需手动处理）"
                content = (
                    f"新版本：{version}\n旧版本：{last_version}\n\n"
                    f"自动下载出错：{e}\n\n"
                    f"详情页：{APKMIRROR_APP_URL}"
                )
                send_serverchan(title, content)
                send_telegram(title, content)
                browser.close()
                sys.exit(1)
        finally:
            browser.close()

    # 2. 删除 R2 里的旧版 whatsapp.apk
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
            f"详情页：{APKMIRROR_APP_URL}"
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
        f"详情页：{APKMIRROR_APP_URL}\n"
    )
    if public_url:
        content += f"下载地址：{public_url}"

    send_serverchan(title, content)
    send_telegram(title, content)
    save_state({"version": version, "url": APKMIRROR_APP_URL})
    print("全部流程完成，通知已发送。")


if __name__ == "__main__":
    main()
