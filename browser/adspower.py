"""
AdsPower REST API client.

AdsPower runs locally on port 50325 (Local API V1) and exposes start/stop/list
endpoints. Each Instagram account lives in its own AdsPower profile so cookies,
fingerprints, and proxies stay isolated. We never run Chrome ourselves — we
ask AdsPower to launch the profile, then attach Selenium via debuggerAddress.

Critical detail: don't call driver.quit() at the end. quit() sends a shutdown
command that kills the Chrome window prematurely; instead, drop the Selenium
reference and let AdsPower's stop_browser API do the actual teardown.
"""
import logging
import time

import requests


class AdsPowerManager:
    def __init__(self, base_url=None, api_key=None, log=None):
        # Lazy import so this module can be imported before config (which
        # reads .env) is fully initialized — useful for unit tests.
        from config import ADSPOWER_URL, ADSPOWER_API_KEY
        self.base_url = (base_url or ADSPOWER_URL).rstrip("/")
        self._api_key = api_key or ADSPOWER_API_KEY
        self._log = log or logging.getLogger("adspower")

    def _params(self, **kw) -> dict:
        """Merge the API key into every request as serial_number."""
        if self._api_key:
            kw["serial_number"] = self._api_key
        return kw

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start_browser(self, user_id):
        """Launch a profile. Returns (selenium_address, debug_port, webdriver_path).

        Retries 3× on transient errors. If the profile genuinely doesn't exist
        AdsPower returns "user_id does not exist" — we raise immediately
        without retrying since waiting won't help.

        Flags:
          ip_tab=1   → opens AdsPower's IP-check tab on launch (visible cue
                       that the proxy is live)
          cdp_mask=1 → masks the CDP runtime so Instagram's anti-bot can't
                       fingerprint Selenium via window.cdc_*
        """
        for attempt in range(3):
            try:
                resp = requests.get(
                    f"{self.base_url}/browser/start",
                    params=self._params(user_id=user_id, ip_tab=1, cdp_mask=1),
                    timeout=30,
                )
                data = resp.json()
                if data.get("code") == 0:
                    ws = data["data"]["ws"]
                    selenium_address = ws.get("selenium")
                    debug_port = data["data"].get("debugging_port")
                    webdriver_path = data["data"].get("webdriver", "")
                    if not selenium_address:
                        raise RuntimeError("No selenium address in AdsPower response")
                    self._log.info(
                        f"[AdsPower] Browser started for {user_id}: {selenium_address}"
                    )
                    return selenium_address, debug_port, webdriver_path

                msg = data.get("msg", "unknown error")
                self._log.warning(
                    f"[AdsPower] Start failed (attempt {attempt+1}): {msg}"
                )
                # Permanent error — abort early. The coordinator will mark
                # this account 'invalid' so we don't keep hammering.
                if "not exist" in msg.lower() or "does not exist" in msg.lower():
                    raise RuntimeError(
                        f"AdsPower profile not found for user_id={user_id}: {msg}"
                    )
                time.sleep(3)
            except requests.RequestException as e:
                self._log.warning(f"[AdsPower] Request error (attempt {attempt+1}): {e}")
                time.sleep(3)

        raise RuntimeError(f"Failed to start AdsPower browser for user_id={user_id}")

    def stop_browser(self, user_id):
        """Best-effort stop. Logged but never raises — close_browser() relies
        on this not throwing during cleanup."""
        try:
            resp = requests.get(
                f"{self.base_url}/browser/stop",
                params=self._params(user_id=user_id),
                timeout=15,
            )
            data = resp.json()
            if data.get("code") == 0:
                self._log.info(f"[AdsPower] Browser stopped for {user_id}")
                return True
            self._log.warning(f"[AdsPower] Stop failed: {data.get('msg')}")
        except Exception as e:
            self._log.warning(f"[AdsPower] Stop error: {e}")
        return False

    # ------------------------------------------------------------------
    # Read-only helpers (used by the GUI)
    # ------------------------------------------------------------------

    def list_profiles(self, page_size: int = 100, max_pages: int = 20):
        """Walk all pages of /user/list and return the combined profile list.

        AdsPower paginates this endpoint — without pagination we'd silently
        truncate users to whatever the API's default page_size is (often 10).
        We walk until a page returns fewer than page_size profiles OR we hit
        max_pages as a safety cap (2000 profiles default).

        Each returned dict typically includes: user_id, name, username,
        domain_name, remark, created_time, last_open_time, group_id,
        group_name, ip_status, fakey, sys_app_cate_id, user_proxy_config.
        We don't normalize fields here — the caller picks what it needs.
        """
        results: list = []
        for page in range(1, max_pages + 1):
            try:
                resp = requests.get(
                    f"{self.base_url}/user/list",
                    params=self._params(page=page, page_size=page_size),
                    timeout=15,
                )
                data = resp.json()
            except Exception as e:
                self._log.warning(f"[AdsPower] List profiles error (page {page}): {e}")
                break

            if data.get("code") != 0:
                msg = data.get("msg", "unknown error")
                self._log.warning(f"[AdsPower] List profiles failed: {msg}")
                break

            chunk = data.get("data", {}).get("list", []) or []
            results.extend(chunk)
            # Last page reached — short-circuit
            if len(chunk) < page_size:
                break

        return results

    def get_2fa_code(self, user_id):
        """If the profile stored a TOTP secret in AdsPower's `fakey` field,
        compute the current 6-digit code. Used only when an account hits
        Instagram's 2FA prompt — the brief assumes accounts are already
        logged in, but we keep this around as a safety net."""
        try:
            resp = requests.get(
                f"{self.base_url}/user/list",
                params=self._params(user_id=user_id),
                timeout=15,
            )
            data = resp.json()
            profiles = data.get("data", {}).get("list", [])
            if profiles:
                secret = profiles[0].get("fakey", "")
                if secret:
                    import pyotp
                    return pyotp.TOTP(secret).now()
        except Exception as e:
            self._log.warning(f"[AdsPower] 2FA error: {e}")
        return None
