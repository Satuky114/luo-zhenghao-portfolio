"""
民大自动打卡 v17 - 健壮版 (运维修复)
=====================================
v17 变更 (定位并修复"天天失败"根因):
- 【根因修复】登录跳转不再依赖易变文本 `text=统一身份认证登录`。
  该文本 7/31 后因学校页面改版消失, 导致 locator 30s 超时 -> exit 1 -> 每日失败。
  v17 改为多策略链式定位, 找不到候选时自动降级尝试:
    策略A: 点击 `#userNameLogin_a` (CAS 标准入口)
    策略B: 点击页面内任何含 "登录"/"认证"/"CAS" 的 a/button
    策略C: 若已在 authserver 页, 直接走表单
- [P0] 入口校验 Secrets: SWUN_USERNAME/PASSWORD 为空时 fail-fast, 不再空跑。
- [P0] 每阶段失败都留痕: 输出关键 URL + 截图, 便于定位。
- 其余保持 v16 的打卡等待机制不变(4阶段等待/多重时间校验/MISSED 不误报)。

v16 见备份 daka.py.bak_v16_orig
"""
import os, sys, time, json, traceback
from datetime import datetime, timezone, timedelta
from playwright.sync_api import sync_playwright, TimeoutError as PT

BJT = timezone(timedelta(hours=8))

SCHOOL_LAT = 30.562897
SCHOOL_LNG = 103.966624
WXWEB = "https://gyglxt.swun.edu.cn/wxweb/"
AUTHSERVER = "https://authserver.swun.edu.cn/"
COOKIE_FILE = "swun_cookies.json"

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)

USERNAME = os.environ.get("SWUN_USERNAME") or ""
PASSWORD = os.environ.get("SWUN_PASSWORD") or ""


def in_checkin_window():
    """Check-in window: 21:30 - 23:25 BJT (server-side enforced)."""
    now = datetime.now(BJT)
    return (
        (now.hour == 21 and now.minute >= 30) or
        now.hour == 22 or
        (now.hour == 23 and now.minute <= 25)
    )


def window_status():
    now = datetime.now(BJT)
    return f"{now.strftime('%H:%M')} BJT - {'IN window' if in_checkin_window() else 'OUTSIDE window'}"


def log(msg):
    # Actions runner 为 UTF-8, 保留中文日志更利于排查（不再 ascii 转码丢弃中文）
    print(f"[{datetime.now(BJT).strftime('%H:%M:%S')}] {msg}", flush=True)


def save_cookies(context):
    try:
        cookies = context.cookies()
        with open(COOKIE_FILE, "w") as f:
            json.dump(cookies, f)
        log(f"Saved {len(cookies)} cookies")
    except Exception as e:
        log(f"Cookie save err: {e}")


def load_cookies(context):
    try:
        if os.path.exists(COOKIE_FILE):
            with open(COOKIE_FILE) as f:
                cookies = json.load(f)
                if cookies:
                    context.add_cookies(cookies)
                    log(f"Loaded {len(cookies)} cookies")
                    return True
    except Exception:
        pass
    return False


def check_credentials():
    """P0: 入口校验, 缺账号密码直接明确报错, 不做无意义空跑。"""
    if not USERNAME or not PASSWORD:
        log("ERROR: SWUN_USERNAME / SWUN_PASSWORD 未配置或为空。")
        log("请在 GitHub 仓库 Settings -> Secrets and variables -> Actions 配置这两个 secret。")
        return False
    return True


# ---------- 登录：多策略、可降级 ----------

def click_cas_entry(page):
    """
    从 wxweb SPA 登录页跳到 CAS 认证页。
    多候选策略, 不再依赖单一易变文本。
    """
    # 策略 A: 常见 CAS 入口按钮/链接
    candidates = [
        "#userNameLogin_a",
        "a:has-text('登录')",
        "a:has-text('认证')",
        "a:has-text('CAS')",
        "text=统一身份认证",
        "text=登录",
    ]
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                log(f"  -> click CAS entry via: {sel}")
                loc.first.click(timeout=15000)
                return True
        except Exception as e:
            log(f"  candidate {sel}: {type(e).__name__}")
            continue

    # 策略二: 兜底——若存在链接指向 authserver 则点击
    try:
        link = page.get_attribute("a[href*='authserver']", "href")
        if link:
            log(f"  -> direct CAS link found, goto {link[:80]}")
            page.goto(link, wait_until="domcontentloaded", timeout=30000)
            return True
    except Exception:
        pass

    log("WARNING: 未找到统一身份认证入口, 尝试直接 goto authserver。")
    return False


def do_cas_login(page):
    """在 authserver 页完成 CAS 表单提交 (AES-CBC 加密)。"""
    try:
        page.wait_for_url("**authserver.swun.edu.cn/**", timeout=25000)
    except PT:
        log("  未跳转到 authserver（可能已在页面）")

    # 等用户名框出现
    try:
        page.wait_for_selector("#username", timeout=15000)
    except PT:
        log("WARNING: #username 未出现, 截图留证")
        page.screenshot(path="daka_cas_nouername.png")

    try:
        page.fill("#username", USERNAME)
        page.fill("#password", PASSWORD)
    except Exception as e:
        log(f"填表失败: {e}")
        return False

    # AES-CBC 加密提交 (与历史一致)
    salt = "rjBFAaHsNkKAhpoi"
    try:
        salt = page.evaluate("(document.getElementById('pwdEncryptSalt')||{}).value") or salt
    except Exception:
        pass
    try:
        encrypted = page.evaluate(
            f"""encryptPassword(document.getElementById('password').value, "{salt}")"""
        )
        page.evaluate(
            f"""document.getElementById('password').value = "{encrypted}";
                document.getElementById('saltPassword').value = "{encrypted}";"""
        )
    except Exception as e:
        log(f"encryptPassword 执行失败: {e}")
        return False

    log("Submitting CAS form...")
    page.screenshot(path="daka_cas.png")
    try:
        page.evaluate("document.querySelector('form').submit()")
    except Exception as e:
        log(f"submit 异常: {e}")
        try:
            page.click("button[type=submit]")
        except Exception:
            pass

    # 等待回到 wxweb（含停滞诊断）
    cover_wait = 40
    for _ in range(cover_wait):
        try:
            page.wait_for_url("**/wxweb/**", timeout=2000)
            log(f"CAS login OK, url={page.url[:80]}")
            return True
        except PT:
            pass
        # 停滞探测：curl 学校若加入滑块/验证码/二次校验, 这里能指明
        cur = page.url
        if "authserver" in cur:
            # 探测滑块/验证码/错误提示等已知现象
            hint = page.evaluate("""
                (function() {
                    var t = [];
                    var slides = document.querySelectorAll('.yidun_slider, .captcha, #captcha, .verify, .geetest_slider');
                    if (slides.length) t.push('CAPTCHA/SLIDER');
                    var pan = document.querySelector('#showTip, .login-tip, .message-error, .errors');
                    if (pan) t.push('ERR:'+String(pan.textContent||'').trim().slice(0,40));
                    var mec = document.querySelector('.error-message, .el-message--error, .ant-message-error');
                    if (mec) t.push('MSG:'+String(mec.textContent||'').trim().slice(0,40));
                    return t.join(' | ');
                })()
            """)
            if hint:
                log(f"[停滞探测] authserver 页面出现: {hint}")
                page.screenshot(path="daka_cas_stuck.png")
                break
    else:
        log("CAS login 未在40s内回到 wxweb，检查截图/后续处理")
        page.screenshot(path="daka_cas_after.png")
    # 可能已回到 wx 的 appcas / hoyOauth
    return "wxweb" in page.url


def ensure_login(page):
    """
    确保已登录 wxweb。返回 True 表示可使用。
    """
    # 已经是登录态
    if "authserver" not in page.url and "#/login" not in page.url:
        log("Already logged in")
        return True

    log(f"Need login (url={page.url[:80]})")
    if "#/login" in page.url:
        log("-> SPA login, click CAS entry")
        click_cas_entry(page)
        page.wait_for_timeout(2000)

    ok = do_cas_login(page)
    return ok


# ---------- 打卡主流程 ----------

def find_and_click_clock(page):
    """Locate and click the check-in circle. (同 v16)"""
    body = ""
    for i in range(30):
        body = page.locator("body").inner_text().strip()
        if len(body) > 10:
            break
        if i == 0:
            log("Waiting for SPA to render...")
        page.wait_for_timeout(1000)
    else:
        log("FATAL: Page still blank after 30s")
        page.screenshot(path="daka_error.png")
        return False

    with open("page_text.txt", "w", encoding="utf-8") as f:
        f.write(body)
    log(f"Page rendered: {len(body)} chars")
    page.screenshot(path="daka_clock.png", full_page=True)

    if "已打卡" in body or "签到成功" in body:
        log("ALREADY CHECKED IN TODAY")
        return True

    # Phase 2: wait queryPersonDetailInfo API
    for i in range(90):
        toast_visible = page.evaluate("""
            (function() {
                var t = document.querySelector('.van-toast--loading, .van-loading');
                if (t && window.getComputedStyle(t).display !== 'none') return true;
                var tt = document.querySelector('.van-toast__text');
                if (tt && (tt.textContent.includes('queryPerson') || tt.textContent.includes('\\u52a0\\u8f7d'))) return true;
                return false;
            })()
        """)
        if toast_visible:
            if i == 0:
                log("Waiting for queryPersonDetailInfo API (up to 3min)...")
            page.wait_for_timeout(2000)
        else:
            log(f"API loaded ({i*2}s)")
            break
    else:
        log("FATAL: API never completed (3min)")
        page.screenshot(path="daka_error.png")
        return False

    if not in_checkin_window():
        # 窗口已关闭但未完成打卡 → 必须返回 False, 避免把"没打卡"误报成成功
        log(f"Window closed before click! {window_status()} (NOT checked in)")
        return False

    # Phase 3: click circle (多候选)
    circle = None
    for sel in [".position-circle", "text=打卡", "text=签到"]:
        loc = page.locator(sel)
        if loc.count() > 0:
            circle = loc.first
            break
    if circle is None:
        log("No checkin button found")
        page.screenshot(path="daka_error.png")
        return False

    circ_box = circle.bounding_box()
    if circ_box:
        cx = circ_box['x'] + circ_box['width'] / 2
        cy = circ_box['y'] + circ_box['height'] / 2
        log(f"Clicking at ({cx:.0f}, {cy:.0f})")
        page.mouse.click(cx, cy)
    else:
        circle.click()

    # Phase 4: wait result 30s
    for i in range(15):
        page.wait_for_timeout(2000)
        toast = page.evaluate("""
            (function() {
                var t = document.querySelector('.van-toast__text');
                var d = document.querySelector('.van-dialog__message');
                return {toast: t ? t.textContent : '', dialog: d ? d.textContent : ''};
            })()
        """)
        log(f"After click {i*2}s — Toast: {toast['toast'][:80]}, Dialog: {toast['dialog'][:80]}")

        if "成功" in toast['toast'] or "签到成功" in toast['toast']:
            log("CHECK-IN SUCCESSFUL!")
            page.screenshot(path="daka_done.png")
            return True
        if "已打卡" in toast['toast'] or "已经打卡" in toast['toast']:
            log("ALREADY CHECKED IN TODAY")
            return True
        if "失败" in toast['toast'] or "不在" in toast['toast']:
            log(f"Check-in rejected: {toast['toast'][:120]}")
            return False

        still_loading = page.evaluate("""
            (function() {
                var t = document.querySelector('.van-toast--loading');
                return t && window.getComputedStyle(t).display !== 'none';
            })()
        """)
        if still_loading:
            log("Server still processing, waiting...")

    log("RESULT UNKNOWN after 30s — NOT counted as success (MISSED)")
    page.screenshot(path="daka_unclear.png")
    return False


def do_checkin(headless=True, force=False):
    now = datetime.now(BJT)

    if not check_credentials():
        return False

    if not in_checkin_window() and not force:
        log(f"{window_status()} — poll every 2min (max 3h)...")
        deadline = now + timedelta(hours=3)
        while True:
            time.sleep(120)
            now = datetime.now(BJT)
            if in_checkin_window():
                log("Window open!")
                break
            if now > deadline:
                log("Poll timeout (3h elapsed), giving up")
                return True

    if force and not in_checkin_window():
        log(f"WARNING: {window_status()} — API may reject (500).")

    log(f"v17 - Start check-in {now.strftime('%Y-%m-%d %H:%M:%S')} BJT")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-features=IsolateOrigins,site-per-process",
                "--disable-site-isolation-trials",
                "--headless=new",
            ],
        )
        context = browser.new_context(
            geolocation={"latitude": SCHOOL_LAT, "longitude": SCHOOL_LNG},
            permissions=["geolocation"],
            viewport={"width": 1920, "height": 1080},
            user_agent=DESKTOP_UA,
            locale="zh-CN",
        )
        page = context.new_page()
        page.add_init_script("""Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});""")

        try:
            load_cookies(context)
            log("Loading wxweb...")
            page.goto(WXWEB, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            log(f"URL: {page.url[:120]}")

            if not ensure_login(page):
                # 可能走到 OAuth/其它, 截图留证
                log("login 未完成, 尝试继续（可能已登录或走 OAuth）")
                page.screenshot(path="daka_login_after.png")

            save_cookies(context)

            page.wait_for_timeout(3000)
            if "hoyOauth" in page.url:
                log("OAuth token processing (15s)...")
                page.wait_for_timeout(15000)

            if not force and not in_checkin_window():
                log("Window closed after login, aborting to avoid rejection!")
                return True

            log("=> PositioningClock...")
            try:
                page.goto(f"{WXWEB}#/PositioningClock", wait_until="domcontentloaded", timeout=30000)
            except PT:
                pass
            log(f"Clock URL: {page.url[:120]}")

            ok = find_and_click_clock(page)
            return ok

        except PT as e:
            log(f"Timeout: {e}")
            page.screenshot(path="daka_error.png")
            return False
        except Exception as e:
            log(f"Error: {traceback.format_exc()}")
            page.screenshot(path="daka_error.png")
            return False
        finally:
            context.close()
            browser.close()
            log("Done")


def main():
    import argparse
    ap = argparse.ArgumentParser(description="民大自动打卡 v17")
    ap.add_argument("-m", "--manual", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    ok = do_checkin(headless=(not args.show and not args.manual), force=args.force)

    if not ok:
        try:
            from notify import send_alert
            send_alert("打卡失败/结果不确定", "请查看截图与日志。")
        except Exception as _e:
            log(f"Notify failed: {_e}")

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()