#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每 4 天从 WhatsApp 官网直链下载最新 APK 并直接覆盖 R2（2026-12-10 起）：
不再做版本检测、不比对版本号——每轮运行就是下载、上传、通知、更新记录。
流程：
1. 用 patchright 浏览器+住宅代理打开官网直链
   https://www.whatsapp.com/android/current/WhatsApp.apk
   下载真实 APK，存为 whatsapp.apk
2. 从下载的 APK 里读 versionName（只用于通知和记录，不做跳过判断）
3. 删除 R2 里旧的 whatsapp.apk
4. 把新 APK 上传到 R2（同名 whatsapp.apk，公开链接不变）
5. 通过 Server酱 / Telegram 发送通知：
   版本变了 → "WhatsApp 有新版本啦"；版本没变 → "WhatsApp 已重新上传到 R2（版本未变）"
6. 更新 last_version.json（version=解析出的版本，url=官网直链）

为什么改成这样：APKMirror 的版本检测被 Cloudflare 持续拦截
（Run #7/#8/#10 均失败），官网直链经浏览器+住宅代理可下载
（探针 Run #4 成功，161.00 MB，版本 2.26.48.79），官网页不显示
版本号、requests HEAD/Range 均返回 400，只有浏览器能下。
既然官网能下，就不跟 APKMirror 纠缠了；每 4 天下一次 161MB
（约 1.2GB/月），流量可接受，版本变没变都覆盖，保证 R2 里的
永远是官网最新包。

官网下载关键写法（探针 Run #3 已验证）：
必须用 page.expect_download() 包住 page.goto()，且在 with 块内就地
接住 goto 抛出的 "Download is starting" 异常，否则下载对象会丢
（Run #2 就是这么丢的）。下载超时 600 秒，须大于 50MB 才算成功。

APK 版本解析：AndroidManifest.xml 是二进制 XML，字符串池默认
UTF-16LE 编码，ASCII 正则直接搜原始字节匹配不到，须先按 UTF-16LE
解码再找（再试 UTF-8 与原始字节 ASCII 兜底），见 read_apk_versions()。

注意：文件名固定为 whatsapp.apk，因为公开分享链接已经发布到别的网站，
不能改名。R2 里的对象始终只有一个，上传即同名覆盖。
"""

import json
import os
import re
import sys
import time

import requests

OFFICIAL_APK_URL = "https://www.whatsapp.com/android/current/WhatsApp.apk"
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


def read_apk_versions(apk_path):
    """
    从 APK 的 AndroidManifest.xml 里找出所有候选 versionName。
    二进制 XML 的字符串池默认是 UTF-16LE 编码，ASCII 正则直接搜原始字
    节永远匹配不到（字符间夹着 \\x00），须先按 UTF-16LE 解码再找；
    再试 UTF-8 与原始字节 ASCII 作兜底。
    （与 probe_official.py 的 read_apk_version() 同一解码逻辑，
    这里返回全部候选；read_apk_version() 取排序最大的一个作当前版本。）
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
    # 官网/Cloudflare 认成机器人。走住宅代理可大幅降低被拦截概率。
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
            # 1. 直接从官网下载 APK（不检测版本、不比对）
            print("开始从官网下载 APK ...")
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
                title = "WhatsApp 自动下载失败"
                content = (
                    f"上次记录版本：{last_version}\n\n"
                    f"官网直链下载出错：{e}\n\n"
                    f"未上传到 R2，R2 里仍是旧版；4 天后自动再试一次。\n\n"
                    f"官网直链：{OFFICIAL_APK_URL}"
                )
                send_serverchan(title, content)
                send_telegram(title, content)
                sys.exit(1)

            # 2. 解析 APK 内版本号（只用于通知和记录，不做跳过判断）
            version = read_apk_version(apk_path)
            print(f"APK 内版本号: {version}")
            if not version:
                title = "WhatsApp 自动下载失败"
                content = (
                    f"上次记录版本：{last_version}\n\n"
                    f"官网 APK 已下载但读不出版本号，未上传到 R2。\n\n"
                    f"官网直链：{OFFICIAL_APK_URL}"
                )
                send_serverchan(title, content)
                send_telegram(title, content)
                sys.exit(1)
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
        title = "WhatsApp 自动上传 R2 失败"
        content = (
            f"当前版本：{version}\n旧版本：{last_version}\n\n"
            f"上传 R2 出错：{e}\n\n"
            f"旧版已删，公开链接暂时失效；4 天后自动再试一次。\n\n"
            f"官网直链：{OFFICIAL_APK_URL}"
        )
        send_serverchan(title, content)
        send_telegram(title, content)
        sys.exit(1)

    # 5. 发通知（下载地址固定不变）
    if last_version is None:
        # 首次运行：没有旧版本可比，按"有新版本"发
        title = "WhatsApp 有新版本啦"
        content = (
            f"首次自动下载并上传到 R2\n\n"
            f"当前版本：{version}\n\n"
            f"官网直链：{OFFICIAL_APK_URL}\n"
        )
    elif version != last_version:
        title = "WhatsApp 有新版本啦"
        content = (
            f"检测到 WhatsApp 版本更新\n\n"
            f"旧版本：{last_version}\n"
            f"新版本：{version}\n\n"
            f"官网直链：{OFFICIAL_APK_URL}\n"
        )
    else:
        title = "WhatsApp 已重新上传到 R2（版本未变）"
        content = (
            f"本次从官网重新下载并上传，版本未变\n\n"
            f"当前版本：{version}\n\n"
            f"官网直链：{OFFICIAL_APK_URL}\n"
        )
    if public_url:
        content += f"下载地址：{public_url}"

    send_serverchan(title, content)
    send_telegram(title, content)

    # 6. 更新记录（version=解析出的版本，url=官网直链，不再存失败计数）
    save_state({"version": version, "url": OFFICIAL_APK_URL})
    print("全部流程完成，通知已发送。")


if __name__ == "__main__":
    main()
