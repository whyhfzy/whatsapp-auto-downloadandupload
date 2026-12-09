"""一次性诊断：Uptodown 下载接口是否需要 Turnstile token。

从 /dw 页提取 data-app-id / data-file-id，然后用 requests（走住宅代理）
POST /ajax/app/{app}/file/{file}/download-url，分别试：不带 token、
token 为空。打印状态码与响应前 500 字符。若任一返回 downloadURL，
说明可绕过浏览器直接下载。
只做诊断，不下载、不上传、不发通知。
"""
import os
import re
import requests

DW_URL = "https://whatsapp-messenger.cn.uptodown.com/android/dw"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def get_proxies():
    server = os.environ.get("PROXY_SERVER")
    if not server:
        return None
    user = os.environ.get("PROXY_USERNAME")
    password = os.environ.get("PROXY_PASSWORD")
    if user and password:
        # 账号密码拼进代理地址（仅本进程内使用，不打印）
        scheme, rest = server.split("://", 1)
        auth = f"{scheme}://{user}:{password}@{rest}"
        return {"http": auth, "https": auth}
    return {"http": server, "https": server}


def main():
    proxies = get_proxies()
    print("代理:", "已配置" if proxies else "未配置")
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    r = s.get(DW_URL, proxies=proxies, timeout=30)
    print("GET /dw:", r.status_code, "大小", len(r.content))
    m = re.search(r'data-app-id="(\d+)"[^>]*data-file-id="(\d+)"', r.text)
    if m:
        app_id, file_id = m.group(1), m.group(2)
    else:
        m2 = re.search(r'data-file-id="(\d+)"', r.text)
        app_id = "16786"
        file_id = m2.group(1) if m2 else None
    print("app_id:", app_id, "file_id:", file_id)
    if not file_id:
        print("未找到 file_id，无法测试接口")
        return
    url = (f"https://whatsapp-messenger.cn.uptodown.com/ajax/app/"
           f"{app_id}/file/{file_id}/download-url")
    for label, body in [
        ("无 token 字段", {"onlyXapk": "0"}),
        ("空 token", {"token": "", "onlyXapk": "0"}),
    ]:
        try:
            resp = s.post(url, json=body, proxies=proxies, timeout=30,
                          headers={"X-Requested-With": "XMLHttpRequest",
                                   "Referer": DW_URL,
                                   "Accept": "application/json"})
            print(f"--- {label} ---")
            print("状态码:", resp.status_code)
            print("响应:", resp.text[:500])
        except Exception as e:
            print(f"--- {label} --- 请求异常:", e)


if __name__ == "__main__":
    main()
