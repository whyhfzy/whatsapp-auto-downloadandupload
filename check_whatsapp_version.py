#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
监测 WhatsApp 版本更新并自动下载上传到 R2（混合方案，2026-12-10 起）：
版本检测走 APKMirror，下载走官网直链。
逻辑：
1. 用 patchright 浏览器打开 APKMirror 的 WhatsApp 应用页，
   从 "About WhatsApp X.Y.Z" 取最新稳定版（便宜的页面检查，只做触发）
2. 和上次记录的版本号（存在 last_version.json 里）对比
3. 如果不同：
   a. 在同一浏览器会话里打开官网直链
      https://www.whatsapp.com/android/current/WhatsApp.apk
      下载真实 APK，存为 whatsapp.apk
   b. 从下载的 APK 里读 versionName，须与检测到的版本一致才继续
      （不一致则报错退出、不上传，防止传错版本）
   c. 删除 R2 里旧的 whatsapp.apk
   d. 把新版 whatsapp.apk 上传到 R2（同名）
   e. 通过 Server酱 / Telegram 发送通知（下载地址不变）
   f. 更新记录

为什么混合：APKMirror 的版本页能读、下载流被 Cloudflare 卡住
（Run #7/#8 均失败）；官网直链经浏览器+住宅代理可下载
（探针 Run #3 成功，161.00 MB），但官网页不显示版本号，
requests HEAD/Range 均返回 400，只有浏览器能下。
全切官网意味着每小时完整下一次 161MB 来验版本（约 116GB/月），
混合只在版本号真的变了才下一次，省流量。

官网下载关键写法（探针 Run #3 已验证）：
必须用 page.expect_download() 包住 page.goto()，且在 with 块内就地
接住 goto 抛出的 "Download is starting" 异常，否则下载对象会丢
（Run #2 就是这么丢的）。下载超时 600 秒，须大于 50MB 才算成功。

APK 版本解析：AndroidManifest.xml 是二进制 XML，字符串池默认
UTF-16LE 编码，ASCII 正则直接搜原始字节匹配不到，须先按 UTF-16LE
解码再找（再试 UTF-8 与原始字节 ASCII 兜底），见 read_apk_versions()。

兜底：如果 APKMirror 版本检测连续失败 3 次，改从官网下载一次 APK、
解析版本来判断（161MB 一次，不是每小时）。连续失败次数记在
last_version.json 的 version_check_failures 字段里（随该文件一起
提交回仓库才持久；工作流的提交步骤须加 if: always()，否则脚本
exit 1 时提交步骤不跑、计数丢了）。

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
OFFICIAL_APK_URL = "https://www.whatsapp.com/android/current/WhatsApp.apk"
STATE_FILE = "last_version.json"
DOWNLOAD_DIR = "downloads"
APK_FILENAME = "whatsapp.apk"  # 固定名，公开分享链接就指这个文件
# APKMirror 版本检测连续失败达到该次数，改从官网下载一次 APK 来验版本
MAX_VERSION_CHECK_FAILURES = 3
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


def read_apk_versions(apk_path):
    """
    从 APK 的 AndroidManifest.xml 里找出所有候选 versionName。
    二进制 XML 的字符串池默认是 UTF-16LE 编码，ASCII 正则直接搜原始字
    节永远匹配不到（字符间夹着 \\x00），须先按 UTF-16LE 解码再找；
    再试 UTF-8 与原始字节 ASCII 作兜底。
    （与 probe_official.py 的 read_apk_version() 同一解码逻辑，
    这里返回全部候选，调用方再与检测到的版本比对。）
    返回去重后的版本号列表（排序后）。
    """
    import zipfile

    try:
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("AndroidManifest.xml")
    except Exception as e:
        print(f"读取 APK 内 AndroidManifest.xml 失败: {e}")
        return []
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
    return sorted(candidates)


def read_apk_version(apk_path):
    """返回 APK 内最可能的 versionName（候选里排序最大的一个），读不出返回 None。"""
    vers = read_apk_versions(apk_path)
    return vers[-1] if vers else None


def download_apk_official(page):
    """
    用浏览器+住宅代理打开官网直链下载 APK，存为 whatsapp.apk。
    官网直链返回的是安装包下载，浏览器会触发下载而非加载页面，
    必须用 page.expect_download() 包住 goto，并在 with 块内就地接住
    goto 抛出的 "Download is starting" 异常，否则下载对象会丢
    （探针 Run #2 就是这么丢的；Run #3 验证此写法可用，161.00 MB）。
    requests HEAD/Range 会被官网返回 400，只有浏览器能下。
    返回本地文件路径。
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    file_path = os.path.join(DOWNLOAD_DIR, APK_FILENAME)
    if os.path.exists(file_path):
        os.remove(file_path)

    print(f"官网直链: {OFFICIAL_APK_URL}")
    dl = None
    try:
        with page.expect_download(timeout=600000) as download_info:
            try:
                page.goto(OFFICIAL_APK_URL, timeout=90000)
            except Exception as e:
                # goto 因下载开始而抛 "Download is starting"，这是下载已触发的信号
                print(f"goto 抛错（下载开始的信号）: {e}")
        dl = download_info.value
    except Exception as e:
        raise RuntimeError(f"官网直链下载未触发: {e}")
    if dl is None:
        raise RuntimeError("官网直链未捕获到下载对象。")
    print(f"下载已触发，文件名: {dl.suggested_filename}，来源: {dl.url[:120]}")
    dl.save_as(file_path)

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
    # APKMirror 版本检测连续失败次数（存在 last_version.json 里，随文件提交才持久）
    failures = state.get("version_check_failures", 0)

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
        apk_path = None  # 兜底路径会先把 APK 下好，后面直接用，不再重复下载
        version = None
        try:
            try:
                version = get_latest_version(page)
                # 检测成功：连续失败计数清零（下面各出口保存状态时写回）
                failures = 0
            except Exception as e:
                failures = failures + 1
                # 先把计数存下来（工作流提交步骤加了 if: always()，exit 1 也会提交）
                save_state({"version": last_version, "url": APKMIRROR_APP_URL,
                            "version_check_failures": failures})
                if failures < MAX_VERSION_CHECK_FAILURES:
                    print(f"抓取失败（连续第 {failures} 次）: {e}")
                    # 版本检测失败也要发通知，否则静默退出、用户收不到任何提醒
                    #（Run #7 就是这样丢的：Cloudflare 检查 3 次重试未过，无通知）
                    title = "WhatsApp 版本检测失败（自动重试中）"
                    content = (
                        f"上次记录版本：{last_version}\n\n"
                        f"检测出错：{e}\n\n"
                        f"连续失败 {failures} 次；连续失败 {MAX_VERSION_CHECK_FAILURES} 次后"
                        f"将直接从官网下载一次 APK 来验版本。\n\n"
                        f"每小时会自动再试一次；老仓库 toptizinet 的通知渠道仍在跑，"
                        f"新版本出来不会漏。详情页：{APKMIRROR_APP_URL}"
                    )
                    send_serverchan(title, content)
                    send_telegram(title, content)
                    browser.close()
                    sys.exit(1)

                # 连续失败达到阈值：官网下载兜底（161MB 一次，不是每小时）
                print(f"APKMirror 版本检测连续失败 {failures} 次，"
                      f"改从官网下载一次 APK 来验版本 ...")
                try:
                    apk_path = download_apk_official(page)
                except Exception as de:
                    print(f"兜底下载官网 APK 失败: {de}")
                    try:
                        page.screenshot(path="download-failure.png")
                        with open("download-failure.html", "w", encoding="utf-8") as f:
                            f.write(page.content())
                        print(f"诊断：当前页面标题: {page.title()}")
                        print(f"诊断：当前 URL: {page.url}")
                    except Exception as diag_e:
                        print(f"诊断信息收集失败: {diag_e}")
                    title = "WhatsApp 版本检测失败（APKMirror 与官网兜底均失败）"
                    content = (
                        f"上次记录版本：{last_version}\n\n"
                        f"APKMirror 检测出错：{e}\n"
                        f"官网兜底下载出错：{de}\n\n"
                        f"每小时会自动再试一次；老仓库 toptizinet 的通知渠道仍在跑，"
                        f"新版本出来不会漏。详情页：{APKMIRROR_APP_URL}"
                    )
                    send_serverchan(title, content)
                    send_telegram(title, content)
                    browser.close()
                    sys.exit(1)
                candidates = read_apk_versions(apk_path)
                print(f"官网 APK 内候选版本号: {candidates}")
                apk_version = candidates[-1] if candidates else None
                if not apk_version:
                    title = "WhatsApp 版本检测失败（官网 APK 读不出版本号）"
                    content = (
                        f"上次记录版本：{last_version}\n\n"
                        f"APKMirror 连续失败 {failures} 次后走官网兜底，"
                        f"APK 已下载但读不出版本号，未上传。\n\n"
                        f"详情页：{APKMIRROR_APP_URL}"
                    )
                    send_serverchan(title, content)
                    send_telegram(title, content)
                    browser.close()
                    sys.exit(1)
                version = apk_version
                print(f"兜底验出官网 APK 版本: {version}（上次记录: {last_version}）")

            print(f"当前检测到版本: {version}（上次记录: {last_version}）")

            if last_version is None:
                save_state({"version": version, "url": APKMIRROR_APP_URL,
                            "version_check_failures": 0})
                print("首次运行，已记录版本号，不发送通知，不下载。")
                browser.close()
                return

            if version == last_version:
                print("版本未变化，无需通知。")
                # 兜底路径已经下了一个 APK（仅用于验版本），删掉本地文件
                if apk_path and os.path.exists(apk_path):
                    os.remove(apk_path)
                save_state({"version": version, "url": APKMIRROR_APP_URL,
                            "version_check_failures": 0})
                browser.close()
                return

            # 1. 下载新版 APK（兜底已下好的直接用，不再重复下载）
            if apk_path is None:
                print("检测到新版本，开始从官网下载 APK ...")
                try:
                    apk_path = download_apk_official(page)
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
                    # 检测本身成功了，计数清零后保存，避免下次误触发兜底
                    save_state({"version": last_version, "url": APKMIRROR_APP_URL,
                                "version_check_failures": 0})
                    browser.close()
                    sys.exit(1)
            else:
                print("兜底已下载好官网 APK，直接使用。")

            # 2. 校验 APK 内版本号与检测到的版本一致，不一致不上传
            candidates = read_apk_versions(apk_path)
            print(f"APK 内候选版本号: {candidates}")
            if version not in candidates:
                print(f"APK 内版本号与检测到的版本不一致：检测={version}，APK 内={candidates}")
                title = "WhatsApp 有新版本（下载的 APK 版本不符，未上传）"
                content = (
                    f"检测到新版本：{version}\n旧版本：{last_version}\n\n"
                    f"官网 APK 内读出的版本号：{candidates}，"
                    f"与检测到的版本不一致，未上传到 R2，等下次重试。\n\n"
                    f"详情页：{APKMIRROR_APP_URL}"
                )
                send_serverchan(title, content)
                send_telegram(title, content)
                # 检测本身成功了，计数清零后保存，避免下次误触发兜底
                save_state({"version": last_version, "url": APKMIRROR_APP_URL,
                            "version_check_failures": 0})
                browser.close()
                sys.exit(1)
            print(f"APK 版本校验通过：{version}")
        finally:
            browser.close()

    # 3. 删除 R2 里的旧版 whatsapp.apk
    print("开始删除 R2 里的旧版本 ...")
    try:
        delete_from_r2(APK_FILENAME)
    except Exception as e:
        # 删失败也继续：下一步同名上传会直接覆盖旧版，最终状态一样
        print(f"删除旧版本失败（继续上传覆盖）: {e}")

    # 4. 上传新版到 R2（同名 whatsapp.apk，公开链接不变）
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

    # 5. 发通知（下载地址固定不变）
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
    save_state({"version": version, "url": APKMIRROR_APP_URL,
                "version_check_failures": 0})
    print("全部流程完成，通知已发送。")


if __name__ == "__main__":
    main()
