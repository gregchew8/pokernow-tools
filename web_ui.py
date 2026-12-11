#!/usr/bin/env python3
import os
import sys
import json
import subprocess
import threading
import time
import re
import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.parse

PORT = 8080
WORKING_DIR = os.path.dirname(os.path.abspath(__file__))

# Thread-safe status trackers for running subprocesses
status_lock = threading.Lock()
running_tasks = {
    "announcer": False,
    "settlement": False
}

def run_script_in_background(task_name, cmd):
    global running_tasks
    with status_lock:
        if running_tasks[task_name]:
            return False
        running_tasks[task_name] = True
        
    if task_name == "announcer":
        stdout_path = os.path.join(WORKING_DIR, "output/game_nights_stdout.log")
        stderr_path = os.path.join(WORKING_DIR, "output/game_nights_stderr.log")
    elif task_name == "settlement":
        stdout_path = os.path.join(WORKING_DIR, "output/next_morning_stdout.log")
        stderr_path = os.path.join(WORKING_DIR, "output/next_morning_stderr.log")
    else:
        stdout_path = None
        stderr_path = None

    def worker():
        try:
            print(f"[WebUI] Launching background task: {task_name} -> {' '.join(cmd)}")
            out_f = open(stdout_path, "a", encoding="utf-8") if stdout_path else None
            err_f = open(stderr_path, "a", encoding="utf-8") if stderr_path else None
            try:
                subprocess.run(cmd, cwd=WORKING_DIR, check=True, stdout=out_f, stderr=err_f)
            finally:
                if out_f: out_f.close()
                if err_f: err_f.close()
            print(f"[WebUI] Task {task_name} finished successfully.")
        except Exception as e:
            print(f"[WebUI] Error running task {task_name}: {e}")
        finally:
            with status_lock:
                running_tasks[task_name] = False
                if task_name == "announcer":
                    status_path = os.path.join(WORKING_DIR, "output", "setup_status.json")
                    if os.path.exists(status_path):
                        try:
                            with open(status_path, "r") as f:
                                s_data = json.load(f)
                            if s_data.get("active"):
                                s_data["active"] = False
                                with open(status_path, "w") as f:
                                    json.dump(s_data, f, indent=2)
                        except Exception:
                            pass
                
    t = threading.Thread(target=worker)
    t.daemon = True
    t.start()
    return True

def get_last_log_lines(filepath):
    if not os.path.exists(filepath):
        return "No log file found yet."
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
        
        # We try to extract only the log contents starting from the most recent run
        started_marker = "=== Execution Started:"
        error_marker = "=== Error Occurred:"
        
        last_started_idx = content.rfind(started_marker)
        last_error_idx = content.rfind(error_marker)
        
        # Find the latest of the two headers
        latest_idx = max(last_started_idx, last_error_idx)
        
        if latest_idx != -1:
            return content[latest_idx:]
        else:
            # Fallback to the last 150 lines if no markers exist yet
            lines = content.splitlines()
            return "\n".join(lines[-150:])
    except Exception as e:
        return f"Error reading log file: {e}"

def parse_last_timestamp(content, marker):
    idx = content.rfind(marker)
    if idx == -1:
        return None
    # Extract the line containing the marker
    line_end = content.find("\n", idx)
    line = content[idx:line_end] if line_end != -1 else content[idx:]
    try:
        ts_str = line.split(marker)[1].split("===")[0].strip()
        import datetime
        return datetime.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
    except:
        return None

ACKNOWLEDGED_ERRORS_FILE = os.path.join(WORKING_DIR, "data/acknowledged_errors.json")

def load_acknowledged_errors():
    if os.path.exists(ACKNOWLEDGED_ERRORS_FILE):
        try:
            with open(ACKNOWLEDGED_ERRORS_FILE, "r") as f:
                return set(json.load(f))
        except:
            return set()
    return set()

def save_acknowledged_error(error_id):
    acknowledged = load_acknowledged_errors()
    acknowledged.add(error_id)
    os.makedirs(os.path.dirname(ACKNOWLEDGED_ERRORS_FILE), exist_ok=True)
    try:
        with open(ACKNOWLEDGED_ERRORS_FILE, "w") as f:
            json.dump(list(acknowledged), f)
        return True
    except Exception as e:
        print(f"[WebUI] Error saving acknowledged error: {e}")
        return False

def triage_single_error(source, out_content, err_content):
    import re
    combined = (out_content + "\n" + err_content).lower()
    if source == "settlement":
        nickname_match = re.search(r"player with nickname '([^']+)' not found", combined)
        if nickname_match:
            nickname = nickname_match.group(1)
            return {
                "title": "Missing Player Payment Mapping",
                "explanation": f"The settlement engine failed because a player with the nickname '{nickname}' is not registered in your player database.",
                "steps": [
                    "Open your player database Google Sheet.",
                    f"Add a new row mapping nickname <span class='copyable-badge' onclick='copyTextToClipboard(\"{nickname}\")' title='Click to copy nickname'>{nickname} 📋</span> to their Venmo handle.",
                    "Wait 5 seconds for Google Drive sync, then click 'Run Manual Settlement' again."
                ]
            }
        if "smtpauthenticationerror" in combined:
            return {
                "title": "Email Authentication (SMTP) Failed (Settlement)",
                "explanation": "The email notification script could not log into your Gmail account during settlement. This is usually due to an incorrect or revoked Google App Password.",
                "steps": [
                    "Verify that EMAIL_SENDER is set correctly in your .env file.",
                    "Generate a new Google App Password from your Google Account security settings.",
                    "Update EMAIL_PASSWORD in your local .env file with the new 16-character App Password."
                ]
            }
        return {
            "title": "Settlement Execution Crash",
            "explanation": "The morning settlement task encountered an unexpected Python exception.",
            "steps": [
                "Review the Settlement Errors log below for the full traceback.",
                "Verify that your input data files (like payment_info.csv or local data files) are not corrupted."
            ]
        }
    else: # announcer
        if "smtpauthenticationerror" in combined:
            return {
                "title": "Email Authentication (SMTP) Failed (Announcer)",
                "explanation": "The email notification script could not log into your Gmail account during table announcements. This is usually due to an incorrect or revoked Google App Password.",
                "steps": [
                    "Verify that EMAIL_SENDER is set correctly in your .env file.",
                    "Generate a new Google App Password from your Google Account security settings.",
                    "Update EMAIL_PASSWORD in your local .env file with the new 16-character App Password."
                ]
            }
        if "executable doesn't exist" in combined or "looks like playwright was just installed" in combined:
            return {
                "title": "Playwright Browser Executable Missing",
                "explanation": "The automated browser binary was deleted or is missing from the local cache.",
                "steps": [
                    "Open a terminal on your Mac Mini.",
                    "Run the following command to reinstall Chromium to the persistent directory:",
                    "  PLAYWRIGHT_BROWSERS_PATH=./playwright-browsers python3 -m playwright install chromium"
                ]
            }
        if "timeout 25000ms exceeded" in combined or "failed to create/load game room" in combined or "targetclosederror" in combined:
            return {
                "title": "Poker Now Creation Timeout (Possible Anti-Bot Block)",
                "explanation": "The script timed out while waiting for Poker Now to create the table. This usually means the browser was blocked by a Cloudflare Turnstile captcha or your session has expired.",
                "steps": [
                    "Open a terminal on the Mac Mini.",
                    "Run 'python3 login.py' to launch a headed browser.",
                    "Log into Poker Now again in the visible browser window, then press ENTER in the terminal to save your login session."
                ]
            }
        if "google.auth.exceptions" in combined or "calendar_credentials.json" in combined:
            return {
                "title": "Google Calendar Authentication Failed",
                "explanation": "The announcer script could not authenticate with the Google Calendar API.",
                "steps": [
                    "Ensure that calendar_credentials.json is present in the root folder.",
                    "Verify the CALENDAR_ID in your .env file matches the shared calendar's settings."
                ]
            }
        return {
            "title": "Game Announcer Execution Crash",
            "explanation": "The table creation task encountered an unexpected Python exception.",
            "steps": [
                "Review the Announcer Errors log below for the full traceback.",
                "Verify that schedule.json has correct syntax and formats."
            ]
        }

def parse_all_errors_from_logs(source):
    import re
    import datetime
    if source == "announcer":
        stderr_path = os.path.join(WORKING_DIR, "output/game_nights_stderr.log")
        stdout_path = os.path.join(WORKING_DIR, "output/game_nights_stdout.log")
    else:
        stderr_path = os.path.join(WORKING_DIR, "output/next_morning_stderr.log")
        stdout_path = os.path.join(WORKING_DIR, "output/next_morning_stdout.log")

    if not os.path.exists(stderr_path):
        return []
    try:
        with open(stderr_path, "r", encoding="utf-8") as f:
            content = f.read()
    except:
        return []

    errors = []
    pattern = r"=== Error Occurred:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*==="
    matches = list(re.finditer(pattern, content))

    stdout_content = ""
    if os.path.exists(stdout_path):
        try:
            with open(stdout_path, "r", encoding="utf-8") as sf:
                stdout_content = sf.read()
        except:
            pass

    for i, m in enumerate(matches):
        ts_str = m.group(1)
        start_idx = m.end()
        end_idx = matches[i+1].start() if i + 1 < len(matches) else len(content)
        err_chunk = content[start_idx:end_idx].strip()

        stdout_chunk = ""
        if stdout_content:
            start_pattern = r"=== Execution Started:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*==="
            start_matches = list(re.finditer(start_pattern, stdout_content))
            best_match = None
            for sm in start_matches:
                if sm.group(1) == ts_str:
                    best_match = sm
                    break
            if not best_match and start_matches:
                try:
                    err_dt = datetime.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                    best_diff = None
                    for sm in start_matches:
                        sm_dt = datetime.datetime.strptime(sm.group(1), "%Y-%m-%d %H:%M:%S")
                        if sm_dt <= err_dt:
                            diff = (err_dt - sm_dt).total_seconds()
                            if best_diff is None or diff < best_diff:
                                best_diff = diff
                                best_match = sm
                except:
                    pass
            if best_match:
                sm_idx = start_matches.index(best_match)
                st_start = best_match.end()
                st_end = start_matches[sm_idx+1].start() if sm_idx + 1 < len(start_matches) else len(stdout_content)
                stdout_chunk = stdout_content[st_start:st_end].strip()

        diag = triage_single_error(source, stdout_chunk, err_chunk)
        errors.append({
            "id": f"{source}-{ts_str.replace(' ', '_').replace(':', '_')}",
            "timestamp": ts_str,
            "source": source,
            "title": diag["title"],
            "explanation": diag["explanation"],
            "steps": diag["steps"]
        })
    return errors

def get_recent_errors_history():
    all_errors = parse_all_errors_from_logs("announcer") + parse_all_errors_from_logs("settlement")
    import datetime
    def parse_dt(x):
        try:
            return datetime.datetime.strptime(x["timestamp"], "%Y-%m-%d %H:%M:%S")
        except:
            return datetime.datetime.min
    all_errors.sort(key=parse_dt, reverse=True)
    acknowledged = load_acknowledged_errors()
    for err in all_errors:
        err["acknowledged"] = err["id"] in acknowledged
    return all_errors[:3]

def triage_logs(a_out, a_err, s_out, s_err):
    import datetime
    
    # Default state: No runs or unknown state
    diagnosis = {
        "status": "info",
        "title": "Awaiting System Run",
        "explanation": "No active tasks have failed or succeeded yet in this monitoring session.",
        "steps": ["Click 'Start Table Setup' or 'Run Manual Settlement' to begin."]
    }

    # Extract last execution started and error timestamps
    a_start = parse_last_timestamp(a_out, "=== Execution Started:")
    a_error = parse_last_timestamp(a_err, "=== Error Occurred:")
    
    s_start = parse_last_timestamp(s_out, "=== Execution Started:")
    s_error = parse_last_timestamp(s_err, "=== Error Occurred:")

    # Determine if the last Announcer and Settlement runs failed
    # If the last start timestamp is greater than the last error timestamp, it succeeded!
    # (If a timestamp is None, we assume there is no event of that type).
    a_failed = False
    if a_error:
        if not a_start or a_error >= a_start:
            a_failed = True
            
    s_failed = False
    if s_error:
        if not s_start or s_error >= s_start:
            s_failed = True

    # If the last runs did not fail, check for successes to display success banners
    if not a_failed and not s_failed:
        # Check for successes
        if s_start and "settlement completed!" in s_out.lower():
            return {
                "status": "success",
                "title": "Settlement Runs Operational",
                "explanation": "The last settlement was completed successfully. Transactions were optimized, and payout emails were sent to the group address.",
                "steps": ["No actions required. All morning settlements are fully operational."]
            }
        if a_start and "success: created" in a_out.lower():
            return {
                "status": "success",
                "title": "Table Creations Operational",
                "explanation": "The last game night tables were created successfully, clipboard links updated, emails sent, and calendar events synced.",
                "steps": ["No actions required. Active table links are displayed in the panel above."]
            }
        return diagnosis

    # If we reached here, at least one of the runs failed.
    # Determine which ran more recently or failed last.
    # We will prioritize triaging the one that failed most recently.
    announcer_failed_last = True
    if a_failed and s_failed:
        if a_error and s_error and s_error > a_error:
            announcer_failed_last = False
    elif s_failed:
        announcer_failed_last = False

    if not announcer_failed_last:
        # Triage Settlement errors
        s_combined = (s_out + "\n" + s_err).lower()
        nickname_match = re.search(r"player with nickname '([^']+)' not found", s_combined)
        if nickname_match:
            nickname = nickname_match.group(1)
            return {
                "status": "error",
                "title": "Missing Player Payment Mapping",
                "explanation": f"The settlement engine failed because a player with the nickname '{nickname}' is not registered in your player database.",
                "steps": [
                    "Open your player database Google Sheet.",
                    f"Add a new row mapping nickname <span class='copyable-badge' onclick='copyTextToClipboard(\"{nickname}\")' title='Click to copy nickname'>{nickname} 📋</span> to their Venmo handle.",
                    "Wait 5 seconds for Google Drive sync, then click 'Run Manual Settlement' again."
                ]
            }

        if "smtpauthenticationerror" in s_combined:
            return {
                "status": "error",
                "title": "Email Authentication (SMTP) Failed (Settlement)",
                "explanation": "The email notification script could not log into your Gmail account during settlement. This is usually due to an incorrect or revoked Google App Password.",
                "steps": [
                    "Verify that EMAIL_SENDER is set correctly in your .env file.",
                    "Generate a new Google App Password from your Google Account security settings.",
                    "Update EMAIL_PASSWORD in your local .env file with the new 16-character App Password."
                ]
            }

        # General Settlement crash
        return {
            "status": "error",
            "title": "Settlement Execution Crash",
            "explanation": "The morning settlement task encountered an unexpected Python exception.",
            "steps": [
                "Review the Settlement Errors log below for the full traceback.",
                "Verify that your input data files (like payment_info.csv or local data files) are not corrupted."
            ]
        }
    else:
        # Triage Announcer errors
        a_combined = (a_out + "\n" + a_err).lower()
        if "smtpauthenticationerror" in a_combined:
            return {
                "status": "error",
                "title": "Email Authentication (SMTP) Failed (Announcer)",
                "explanation": "The email notification script could not log into your Gmail account during table announcements. This is usually due to an incorrect or revoked Google App Password.",
                "steps": [
                    "Verify that EMAIL_SENDER is set correctly in your .env file.",
                    "Generate a new Google App Password from your Google Account security settings.",
                    "Update EMAIL_PASSWORD in your local .env file with the new 16-character App Password."
                ]
            }

        if "executable doesn't exist" in a_combined or "looks like playwright was just installed" in a_combined:
            return {
                "status": "error",
                "title": "Playwright Browser Executable Missing",
                "explanation": "The automated browser binary was deleted or is missing from the local cache.",
                "steps": [
                    "Open a terminal on your Mac Mini.",
                    "Run the following command to reinstall Chromium to the persistent directory:",
                    "  PLAYWRIGHT_BROWSERS_PATH=./playwright-browsers python3 -m playwright install chromium"
                ]
            }

        if "timeout 25000ms exceeded" in a_combined or "failed to create/load game room" in a_combined:
            return {
                "status": "error",
                "title": "Poker Now Creation Timeout (Possible Anti-Bot Block)",
                "explanation": "The script timed out while waiting for Poker Now to create the table. This usually means the browser was blocked by a Cloudflare Turnstile captcha or your session has expired.",
                "steps": [
                    "Open a terminal on the Mac Mini.",
                    "Run 'python3 login.py' to launch a headed browser.",
                    "Log into Poker Now again in the visible browser window, then press ENTER in the terminal to save your login session."
                ]
            }

        if "google.auth.exceptions" in a_combined or "calendar_credentials.json" in a_combined:
            return {
                "status": "error",
                "title": "Google Calendar Authentication Failed",
                "explanation": "The announcer script could not authenticate with the Google Calendar API.",
                "steps": [
                    f"Ensure that calendar_credentials.json is present in the root folder {WORKING_DIR}.",
                    "Verify the CALENDAR_ID in your .env file matches the shared calendar's settings."
                ]
            }

        # General Announcer crash
        return {
            "status": "error",
            "title": "Game Announcer Execution Crash",
            "explanation": "The table creation task encountered an unexpected Python exception.",
            "steps": [
                "Review the Announcer Errors log below for the full traceback.",
                "Verify that schedule.json has correct syntax and formats."
            ]
        }

class WebUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Silence standard HTTP requests logging in stdout
        pass

    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(self.get_html_dashboard().encode("utf-8"))
        elif self.path == "/analytics":
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(self.get_html_analytics().encode("utf-8"))
        elif self.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            
            # Load last created games
            last_games = {}
            games_json_path = os.path.join(WORKING_DIR, "last_created_games.json")
            if os.path.exists(games_json_path):
                try:
                    with open(games_json_path, "r") as f:
                        last_games = json.load(f)
                except:
                    pass

            # Load pending email draft
            pending_email = {}
            pending_email_path = os.path.join(WORKING_DIR, "pending_email.json")
            if os.path.exists(pending_email_path):
                try:
                    with open(pending_email_path, "r") as f:
                        draft_data = json.load(f)
                        pending_email = {
                            "has_draft": True,
                            "subject": draft_data.get("subject"),
                            "type": draft_data.get("type")
                        }
                except:
                    pass

            with status_lock:
                a_stdout = get_last_log_lines(os.path.join(WORKING_DIR, "output/game_nights_stdout.log"))
                a_stderr = get_last_log_lines(os.path.join(WORKING_DIR, "output/game_nights_stderr.log"))
                s_stdout = get_last_log_lines(os.path.join(WORKING_DIR, "output/next_morning_stdout.log"))
                s_stderr = get_last_log_lines(os.path.join(WORKING_DIR, "output/next_morning_stderr.log"))
                
                diagnosis = triage_logs(a_stdout, a_stderr, s_stdout, s_stderr)
                
                # Extract timestamps
                a_start = parse_last_timestamp(a_stdout, "=== Execution Started:")
                a_error = parse_last_timestamp(a_stderr, "=== Error Occurred:")
                s_start = parse_last_timestamp(s_stdout, "=== Execution Started:")
                s_error = parse_last_timestamp(s_stderr, "=== Error Occurred:")
                
                a_err_current = False
                if a_error:
                    if not a_start or a_error >= a_start:
                        a_err_current = True
                
                s_err_current = False
                if s_error:
                    if not s_start or s_error >= s_start:
                        s_err_current = True

                # Determine active diagnosis timestamp
                diag_ts = None
                if diagnosis.get("status") == "success":
                    if "settlement" in diagnosis.get("title", "").lower():
                        diag_ts = s_start
                    else:
                        diag_ts = a_start
                elif diagnosis.get("status") == "error":
                    diag_ts = a_error if a_err_current else (s_error if s_err_current else (a_error or s_error))
                
                diagnosis["timestamp"] = diag_ts.strftime("%Y-%m-%d %H:%M:%S") if diag_ts else None

                # Determine active error ID and acknowledgment status
                active_id = None
                if diagnosis.get("status") == "error" and diagnosis.get("timestamp"):
                    source_str = "announcer" if (a_err_current or (a_error and not s_error) or (a_error and s_error and a_error > s_error)) else "settlement"
                    ts_normalized = diagnosis["timestamp"].replace(" ", "_").replace(":", "_")
                    active_id = f"{source_str}-{ts_normalized}"
                
                acknowledged = load_acknowledged_errors()
                diagnosis["id"] = active_id
                diagnosis["acknowledged"] = (active_id in acknowledged) if active_id else False

                # Check if schedule is skipped for tonight
                skip_schedule_tonight = False
                skip_path = os.path.join(WORKING_DIR, "skip_schedule.txt")
                if os.path.exists(skip_path):
                    try:
                        with open(skip_path, "r") as f:
                            skip_date = f.read().strip()
                        if skip_date == datetime.datetime.now().strftime("%Y-%m-%d"):
                            skip_schedule_tonight = True
                    except:
                        pass

                setup_status = {}
                setup_status_file = os.path.join(WORKING_DIR, "output", "setup_status.json")
                if os.path.exists(setup_status_file):
                    try:
                        with open(setup_status_file, "r") as f:
                            setup_status = json.load(f)
                    except Exception:
                        pass

                status = {
                    "announcer_running": running_tasks["announcer"],
                    "settlement_running": running_tasks["settlement"],
                    "setup_status": setup_status,
                    "last_games": last_games,
                    "announcer_stdout": a_stdout,
                    "announcer_stderr": a_stderr,
                    "settlement_stdout": s_stdout,
                    "settlement_stderr": s_stderr,
                    "diagnosis": diagnosis,
                    "announcer_start_time": a_start.strftime("%Y-%m-%d %H:%M:%S") if a_start else None,
                    "announcer_error_time": a_error.strftime("%Y-%m-%d %H:%M:%S") if a_error else None,
                    "announcer_error_is_current": a_err_current,
                    "settlement_start_time": s_start.strftime("%Y-%m-%d %H:%M:%S") if s_start else None,
                    "settlement_error_time": s_error.strftime("%Y-%m-%d %H:%M:%S") if s_error else None,
                    "settlement_error_is_current": s_err_current,
                    "server_time": datetime.datetime.now().strftime("%A, %b %d, %Y - %I:%M:%S %p"),
                    "pending_email": pending_email,
                    "errors_history": get_recent_errors_history(),
                    "skip_schedule_tonight": skip_schedule_tonight
                }
            self.wfile.write(json.dumps(status).encode("utf-8"))
        elif self.path == "/api/execution-times":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            
            import plistlib
            def get_hour_minute(plist_name, default_hour):
                path = os.path.expanduser(f"~/Library/LaunchAgents/{plist_name}")
                if os.path.exists(path):
                    try:
                        with open(path, 'rb') as f:
                            pl = plistlib.load(f)
                            intervals = pl.get("StartCalendarInterval", [])
                            if intervals and len(intervals) > 0:
                                h = intervals[0].get("Hour", default_hour)
                                m = intervals[0].get("Minute", 0)
                                return f"{h:02d}:{m:02d}"
                    except Exception as e:
                        print(f"[WebUI] Error reading {plist_name}: {e}")
                return f"{default_hour:02d}:00"
                
            game_nights_time = get_hour_minute("com.pokernow.game_nights.plist", 17)
            next_morning_time = get_hour_minute("com.pokernow.next_morning.plist", 8)
            
            self.wfile.write(json.dumps({
                "setup_time": game_nights_time,
                "settlement_time": next_morning_time
            }).encode("utf-8"))
        elif self.path == "/api/schedule":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            schedule_path = os.path.join(WORKING_DIR, "schedule.json")
            schedule_data = {}
            if os.path.exists(schedule_path):
                try:
                    with open(schedule_path, "r") as f:
                        schedule_data = json.load(f)
                except Exception as e:
                    print(f"[WebUI] Error reading schedule.json: {e}")
            self.wfile.write(json.dumps(schedule_data).encode("utf-8"))
        elif self.path == "/api/activity-logs":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            activity_file = os.path.join(WORKING_DIR, "output", "admin_activity.json")
            logs = []
            if os.path.exists(activity_file):
                try:
                    with open(activity_file, "r") as f:
                        logs = json.load(f)
                except Exception as e:
                    print(f"[WebUI] Error reading admin_activity.json: {e}")
            self.wfile.write(json.dumps({"logs": logs}).encode("utf-8"))
        elif self.path.startswith("/api/player-stats"):
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            
            parsed_url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed_url.query)
            
            start_date = query.get("start_date", [None])[0]
            end_date = query.get("end_date", [None])[0]
            
            try:
                from db_client import DBClient
                db = DBClient()
                stats = db.get_player_stats(start_date, end_date)
                history = db.get_player_history(start_date, end_date)
                
                # Fetch all unique session dates
                sessions_cursor = db.execute("SELECT ledger_date, filename FROM sessions ORDER BY ledger_date DESC")
                sessions = [{"date": str(r[0]), "filename": r[1]} if db.is_postgres else {"date": str(r["ledger_date"]), "filename": r["filename"]} for r in sessions_cursor.fetchall()]
                
                self.wfile.write(json.dumps({
                    "success": True,
                    "stats": stats,
                    "history": history,
                    "sessions": sessions,
                    "db_type": "Postgres" if db.is_postgres else f"SQLite (Fallback: {db.error_msg})"
                }).encode("utf-8"))
            except Exception as e:
                self.wfile.write(json.dumps({
                    "success": False,
                    "error": str(e)
                }).encode("utf-8"))
        elif self.path.startswith("/api/delete-session"):
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            
            parsed_url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed_url.query)
            date_str = query.get("date", [None])[0]
            
            try:
                from db_client import DBClient
                db = DBClient()
                if not date_str:
                    raise Exception("Missing date parameter")
                db.delete_session(date_str)
                self.wfile.write(json.dumps({"success": True}).encode("utf-8"))
            except Exception as e:
                self.wfile.write(json.dumps({
                    "success": False,
                    "error": str(e)
                }).encode("utf-8"))
        elif self.path == "/api/staged-queue":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                import stage_manager
                summary = stage_manager.get_staged_queue_summary()
                self.wfile.write(json.dumps({"success": True, "staged": summary}).encode("utf-8"))
            except Exception as e:
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode("utf-8"))
        else:
            self.send_error(404, "Not Found")

    def do_POST(self):
        if self.path == "/api/run-announcer":
            content_length = int(self.headers.get('Content-Length', 0))
            cmd = [sys.executable, "announce_games.py"]
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    if payload.get("test", False):
                        cmd += ["--test"]
                    if payload.get("draft", False):
                        cmd += ["--draft"]
                    if payload.get("day"):
                        cmd += ["--day", str(payload["day"])]
                except Exception as e:
                    print(f"[WebUI] Error parsing run-announcer payload: {e}")
            success = run_script_in_background("announcer", cmd)
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/run-settlement":
            content_length = int(self.headers.get('Content-Length', 0))
            cmd = [sys.executable, "auto_settle.py"]
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    desc = payload.get("description", "").strip()
                    gids = payload.get("game_ids", [])
                    is_test = payload.get("test", False)
                    is_draft = payload.get("draft", False)
                    if desc:
                        cmd += ["--description", desc]
                    if gids:
                        cmd += ["--game_ids"] + gids
                    if is_test:
                        cmd += ["--no-email"]
                    if is_draft:
                        cmd += ["--draft"]
                except Exception as e:
                    print(f"[WebUI] Error parsing run-settlement payload: {e}")
            else:
                cmd += ["--force"]

            success = run_script_in_background("settlement", cmd)
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/schedule":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            try:
                new_schedule = json.loads(post_data.decode("utf-8"))
                schedule_path = os.path.join(WORKING_DIR, "schedule.json")
                with open(schedule_path, "w") as f:
                    json.dump(new_schedule, f, indent=4)
                
                # Send the HTTP response BEFORE reloading daemons.
                # setup_local_scheduler.py calls launchctl unload/load on the web_ui
                # plist which would kill this very request if run synchronously.
                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True}).encode("utf-8"))
                
                # Reload daemons and sync in a daemon thread so the response is
                # already delivered before launchctl touches the web_ui process.
                def _post_save():
                    try:
                        subprocess.run([sys.executable, "setup_local_scheduler.py"], cwd=WORKING_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception as ex:
                        print(f"[WebUI] Error reloading scheduler: {ex}")
                    try:
                        subprocess.run(["./sync_to_drive.sh"], cwd=WORKING_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
                t = threading.Thread(target=_post_save, daemon=True)
                t.start()
                return
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode("utf-8"))
        elif self.path == "/api/run-adhoc":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            try:
                payload = json.loads(post_data.decode("utf-8"))
                if isinstance(payload, dict) and "config" in payload:
                    adhoc_config = payload["config"]
                    is_draft = payload.get("draft", False)
                else:
                    adhoc_config = payload
                    is_draft = False
                config_str = json.dumps(adhoc_config)
                cmd = [sys.executable, "announce_games.py", "--config", config_str, "--adhoc"]
                if is_draft:
                    cmd += ["--draft"]
                success = run_script_in_background("announcer", cmd)
                self.send_response(200 if success else 409)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode("utf-8"))
        elif self.path == "/api/stage-batch":
            content_length = int(self.headers.get('Content-Length', 0))
            days = 2
            target_dates = []
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    days = payload.get("days", 2)
                    target_dates = payload.get("dates", [])
                except Exception as e:
                    print(f"[WebUI] Error parsing stage-batch payload: {e}")
            cmd = [sys.executable, "batch_stage_games.py"]
            if target_dates:
                cmd += ["--dates", ",".join(target_dates)]
            else:
                cmd += ["--days", str(days)]
            success = run_script_in_background("announcer", cmd)
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/purge-staged":
            content_length = int(self.headers.get('Content-Length', 0))
            date_to_purge = ""
            purge_all = False
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    date_to_purge = payload.get("date", "")
                    purge_all = payload.get("all", False)
                except Exception as e:
                    print(f"[WebUI] Error parsing purge-staged payload: {e}")
            import stage_manager
            if purge_all:
                stage_manager.purge_all_staged()
                success = True
            elif date_to_purge:
                success, _ = stage_manager.purge_staged_day(date_to_purge)
            else:
                success = False
            self.send_response(200 if success else 400)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/regenerate-staged":
            content_length = int(self.headers.get('Content-Length', 0))
            date_str = ""
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    date_str = payload.get("date", "")
                except Exception as e:
                    print(f"[WebUI] Error parsing regenerate-staged payload: {e}")
            if date_str:
                import stage_manager
                stage_manager.purge_staged_day(date_str)
                cmd = [sys.executable, "batch_stage_games.py", "--date", date_str]
                success = run_script_in_background("announcer", cmd)
            else:
                success = False
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/verify-staged":
            content_length = int(self.headers.get('Content-Length', 0))
            date_str = ""
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    date_str = payload.get("date", "")
                except Exception as e:
                    pass
            import stage_manager
            if date_str:
                res = stage_manager.verify_staged_batch_health(date_str, run_http_probe=True)
            else:
                staged = stage_manager.load_staged_games()
                res = {d: stage_manager.verify_staged_batch_health(d, run_http_probe=True) for d in staged}
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": True, "result": res}).encode("utf-8"))
        elif self.path == "/api/announce-staged":
            content_length = int(self.headers.get('Content-Length', 0))
            date_str = ""
            draft_flag = False
            if content_length > 0:
                try:
                    post_data = self.rfile.read(content_length)
                    payload = json.loads(post_data.decode("utf-8"))
                    date_str = payload.get("date", "")
                    draft_flag = payload.get("draft", False)
                except Exception as e:
                    print(f"[WebUI] Error parsing announce-staged payload: {e}")
            if date_str:
                cmd = [sys.executable, "announce_games.py", "--date", date_str, "--force"]
                if draft_flag:
                    cmd += ["--draft"]
                success = run_script_in_background("announcer", cmd)
            else:
                success = False
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/approve-email":
            task_type = "announcer"
            pending_email_path = os.path.join(WORKING_DIR, "pending_email.json")
            if os.path.exists(pending_email_path):
                try:
                    with open(pending_email_path, "r") as f:
                        draft_data = json.load(f)
                        if draft_data.get("type") == "settlement":
                            task_type = "settlement"
                except:
                    pass
            cmd = [sys.executable, "send_pending_email.py"]
            success = run_script_in_background(task_type, cmd)
            self.send_response(200 if success else 409)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/discard-email":
            pending_email_path = os.path.join(WORKING_DIR, "pending_email.json")
            success = False
            if os.path.exists(pending_email_path):
                try:
                    os.remove(pending_email_path)
                    subprocess.run(["./sync_to_drive.sh"], cwd=WORKING_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    success = True
                except Exception as e:
                    print(f"[WebUI] Error deleting draft: {e}")
            self.send_response(200 if success else 500)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/kill-task":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            success = False
            try:
                payload = json.loads(post_data.decode("utf-8"))
                task_name = payload.get("task")
                if task_name in ["announcer", "settlement"]:
                    script_name = "announce_games.py" if task_name == "announcer" else "auto_settle.py"
                    # Terminate the running script
                    subprocess.run(["pkill", "-f", script_name])
                    # Terminate any Chrome instances tied to the profile
                    subprocess.run(["pkill", "-f", "chrome-profile"])
                    
                    with status_lock:
                        running_tasks[task_name] = False
                    success = True
            except Exception as e:
                print(f"[WebUI] Error killing task: {e}")
            self.send_response(200 if success else 400)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/acknowledge-error":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            success = False
            try:
                payload = json.loads(post_data.decode("utf-8"))
                error_id = payload.get("id")
                if error_id:
                    success = save_acknowledged_error(error_id)
            except Exception as e:
                print(f"[WebUI] Error acknowledging error: {e}")
            self.send_response(200 if success else 400)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/execution-times":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            success = False
            try:
                payload = json.loads(post_data.decode("utf-8"))
                setup_time = payload.get("setup_time")
                settlement_time = payload.get("settlement_time")
                
                import plistlib
                def set_hour_minute(plist_name, time_str):
                    if not time_str: return
                    path = os.path.expanduser(f"~/Library/LaunchAgents/{plist_name}")
                    if os.path.exists(path):
                        h, m = map(int, time_str.split(':'))
                        with open(path, 'rb') as f:
                            pl = plistlib.load(f)
                        intervals = pl.get("StartCalendarInterval", [])
                        for i in intervals:
                            i["Hour"] = h
                            i["Minute"] = m
                        with open(path, 'wb') as f:
                            plistlib.dump(pl, f)
                        
                        subprocess.run(["launchctl", "unload", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        subprocess.run(["launchctl", "load", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                if setup_time:
                    set_hour_minute("com.pokernow.game_nights.plist", setup_time)
                if settlement_time:
                    set_hour_minute("com.pokernow.next_morning.plist", settlement_time)
                
                success = True
            except Exception as e:
                import traceback
                error_str = traceback.format_exc()
                print(f"[WebUI] Error saving execution times: {error_str}")
                with open("/Users/gregchew/pokernow/output/execution_times_debug.log", "w") as f:
                    f.write(error_str)
                
            self.send_response(200 if success else 400)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/toggle-skip-schedule":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            success = False
            try:
                payload = json.loads(post_data.decode("utf-8"))
                skip_it = payload.get("skip", False)
                skip_path = os.path.join(WORKING_DIR, "skip_schedule.txt")
                if skip_it:
                    with open(skip_path, "w") as f:
                        f.write(datetime.datetime.now().strftime("%Y-%m-%d"))
                else:
                    if os.path.exists(skip_path):
                        os.remove(skip_path)
                success = True
            except Exception as e:
                print(f"[WebUI] Error toggling skip schedule: {e}")
            self.send_response(200 if success else 400)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": success}).encode("utf-8"))
        elif self.path == "/api/restart":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"success": True}).encode("utf-8"))
            
            def _perform_restart():
                time.sleep(0.5)
                print("[WebUI] Restarting server process via execv...")
                try:
                    self.server.server_close()
                except Exception:
                    pass
                os.execv(sys.executable, [sys.executable] + sys.argv)
            
            t = threading.Thread(target=_perform_restart, daemon=True)
            t.start()
            return
        else:
            self.send_error(404, "Not Found")

    def get_html_analytics(self):
        return r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Poker Player Analytics</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        :root {
            --bg-color: #0b0f19;
            --card-bg: rgba(22, 28, 45, 0.7);
            --border-color: rgba(255, 255, 255, 0.08);
            --text-color: #e2e8f0;
            --text-muted: #94a3b8;
            --primary: #4f46e5;
            --primary-hover: #6366f1;
            --success: #10b981;
            --danger: #ef4444;
            --glow: 0 0 20px rgba(79, 70, 229, 0.15);
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: 'Outfit', sans-serif;
            background-color: var(--bg-color);
            background-image: 
                radial-gradient(at 0% 0%, rgba(31, 41, 55, 0.3) 0, transparent 50%),
                radial-gradient(at 50% 0%, rgba(79, 70, 229, 0.05) 0, transparent 50%);
            color: var(--text-color);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            padding: 2rem 1rem;
        }

        .container {
            width: 100%;
            max-width: 1000px;
            display: flex;
            flex-direction: column;
            gap: 2rem;
        }

        header {
            text-align: center;
            padding-bottom: 1rem;
            border-bottom: 1px solid var(--border-color);
        }

        h1 {
            font-size: 2.2rem;
            font-weight: 800;
            letter-spacing: -0.05em;
            background: linear-gradient(135deg, #fff 0%, #a5b4fc 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            margin-bottom: 0.5rem;
        }

        .subtitle {
            color: var(--text-muted);
            font-size: 1rem;
        }

        .card {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            padding: 1.5rem;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
            backdrop-filter: blur(12px);
            display: flex;
            flex-direction: column;
            gap: 1rem;
        }

        .full-width {
            grid-column: 1 / -1;
        }

        h2 {
            font-size: 1.25rem;
            font-weight: 600;
            color: #fff;
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
            padding-bottom: 0.5rem;
            margin-bottom: 0.5rem;
        }

        .btn-action {
            padding: 0.6rem 1.2rem;
            border: none;
            border-radius: 8px;
            font-size: 0.9rem;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.2s;
            font-family: inherit;
        }

        .btn-primary {
            background: var(--primary);
            color: #fff;
        }

        .btn-primary:hover {
            background: var(--primary-hover);
        }

        .btn-secondary {
            background: rgba(255, 255, 255, 0.05);
            color: var(--text-color);
            border: 1px solid var(--border-color);
        }

        .btn-secondary:hover {
            background: rgba(255, 255, 255, 0.1);
        }

        /* Filters and grid styles */
        .analytics-filters-card {
            display: flex;
            flex-wrap: wrap;
            gap: 1.5rem;
            align-items: flex-end;
        }
        .filter-group {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
            flex: 1;
            min-width: 180px;
        }
        .filter-group label {
            font-size: 0.75rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--text-muted);
            font-weight: 600;
        }
        .filter-input {
            background: rgba(15, 23, 42, 0.6);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            color: #fff;
            padding: 0.6rem 0.8rem;
            font-family: inherit;
            font-size: 0.9rem;
            outline: none;
            transition: all 0.2s;
        }
        .filter-input:focus {
            border-color: var(--primary);
            box-shadow: 0 0 10px rgba(79, 70, 229, 0.25);
        }
        .stats-summary-row {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 1.25rem;
            width: 100%;
        }
        .summary-card {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 1.25rem;
            backdrop-filter: blur(10px);
            display: flex;
            flex-direction: column;
            gap: 0.35rem;
            transition: all 0.2s;
        }
        .summary-card:hover {
            border-color: rgba(79, 70, 229, 0.2);
            transform: translateY(-2px);
        }
        .summary-card-title {
            font-size: 0.7rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--text-muted);
            font-weight: 600;
        }
        .summary-card-value {
            font-size: 1.6rem;
            font-weight: 800;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .summary-card-desc {
            font-size: 0.75rem;
            color: var(--text-muted);
        }
        /* Custom Instant Tooltip */
        .custom-tooltip {
            position: relative;
            display: inline-block;
        }
        .custom-tooltip .tooltip-text {
            visibility: hidden;
            width: 220px;
            background-color: #1e293b;
            color: #f8fafc;
            text-align: left;
            border: 1px solid #475569;
            border-radius: 6px;
            padding: 8px;
            position: absolute;
            z-index: 100;
            bottom: 125%;
            left: 0;
            transform: none;
            opacity: 0;
            transition: opacity 0.15s ease-in-out;
            box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.4);
            font-size: 0.75rem;
            font-weight: normal;
            pointer-events: none;
            white-space: normal;
        }
        .custom-tooltip:hover .tooltip-text {
            visibility: visible;
            opacity: 1;
        }
        .analytics-main-grid {
            display: grid;
            grid-template-columns: 1fr;
            gap: 1.5rem;
            width: 100%;
        }
        @media (min-width: 1024px) {
            .analytics-main-grid {
                grid-template-columns: 2fr 1fr;
            }
        }
        .stats-table-container {
            overflow-x: auto;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            background: rgba(15, 23, 42, 0.4);
            margin-top: 1rem;
        }
        .stats-table {
            width: 100%;
            border-collapse: collapse;
            text-align: left;
            font-size: 0.9rem;
        }
        .stats-table th {
            border-bottom: 1px solid var(--border-color);
            padding: 0.75rem 1rem;
            color: var(--text-muted);
            font-weight: 600;
            font-size: 0.75rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }
        .stats-table td {
            padding: 0.75rem 1rem;
            border-bottom: 1px solid rgba(255, 255, 255, 0.04);
        }
        .stats-table tr:hover td {
            background: rgba(255, 255, 255, 0.02);
        }
        .stats-table tr {
            transition: background-color 0.2s, border-left-color 0.2s;
        }
        .stats-table tr.table-row-selected td {
            background: rgba(99, 102, 241, 0.1) !important;
        }
        .stats-table tr.table-row-selected {
            border-left: 3px solid var(--primary);
        }
        .badge-positive {
            color: var(--success);
            background: rgba(16, 185, 129, 0.1);
            padding: 2px 6px;
            border-radius: 4px;
            font-weight: 600;
        }
        .badge-negative {
            color: var(--danger);
            background: rgba(239, 68, 68, 0.1);
            padding: 2px 6px;
            border-radius: 4px;
            font-weight: 600;
        }
        .player-checkbox-list {
            max-height: 140px;
            overflow-y: auto;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 0.5rem;
            background: rgba(15, 23, 42, 0.6);
            display: flex;
            flex-direction: column;
            gap: 0.25rem;
        }
        .player-checkbox-item {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            font-size: 0.85rem;
            padding: 0.25rem;
            cursor: pointer;
            user-select: none;
            border-radius: 4px;
        }
        /* Switch styles (OSX Style slide bar toggle) */
        .switch {
            position: relative;
            display: inline-block;
            width: 44px;
            height: 24px;
        }
        .switch input {
            opacity: 0;
            width: 0;
            height: 0;
        }
        .slider {
            position: absolute;
            cursor: pointer;
            top: 0; left: 0; right: 0; bottom: 0;
            background-color: rgba(255, 255, 255, 0.1);
            transition: .2s;
            border-radius: 24px;
            border: 1px solid rgba(255, 255, 255, 0.15);
        }
        .slider:before {
            position: absolute;
            content: "";
            height: 18px;
            width: 18px;
            left: 2px;
            bottom: 2px;
            background-color: #fff;
            transition: .2s;
            border-radius: 50%;
            box-shadow: 0 2px 4px rgba(0, 0, 0, 0.2);
        }
        input:checked + .slider {
            background-color: #10b981;
            border-color: #10b981;
        }
        input:checked + .slider:before {
            transform: translateX(20px);
        }
    </style>
</head>
<body>
    <div class="container">
        <header style="position: relative; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 1rem; margin-bottom: 2rem;">
            <div>
                <h1 style="margin: 0;">Poker Player Analytics</h1>
                <p class="subtitle" style="margin: 5px 0 0 0;">Wins/Losses & Win Rate Performance Dashboard</p>
            </div>
            <div style="display: flex; align-items: center; gap: 0.75rem;">
                <a href="/" style="padding: 0.45rem 0.9rem; background: rgba(255,255,255,0.06); border: 1px solid var(--border-color); color: var(--text-color); text-decoration: none; border-radius: 6px; font-size: 0.85rem; font-weight: 600; display: inline-flex; align-items: center; gap: 0.4rem; transition: all 0.2s;">← Back to Control Panel</a>
                <div id="db-health-badge" style="display: flex; align-items: center; gap: 0.5rem; background: rgba(30, 41, 59, 0.5); padding: 0.5rem 1rem; border-radius: 20px; border: 1px solid var(--border-color); font-size: 0.85rem; font-weight: 600; color: var(--text-muted);">
                    <span id="db-health-light" style="width: 8px; height: 8px; border-radius: 50%; background: #94a3b8; box-shadow: 0 0 8px #94a3b8; display: inline-block; transition: all 0.3s ease;"></span>
                    <span id="db-health-text">DB Connecting...</span>
                </div>
            </div>
        </header>

        <!-- Filters -->
        <div class="card full-width">
            <h2>Filters & Selection</h2>
            <div class="analytics-filters-card">
                <div style="display: flex; flex-direction: column; gap: 0.5rem; flex: 2; min-width: 360px;">
                    <div style="display: flex; gap: 1rem; width: 100%;">
                        <div class="filter-group" style="margin: 0;">
                            <label for="filter-start-date">Start Date</label>
                            <input type="date" id="filter-start-date" class="filter-input" onchange="loadAnalyticsData()">
                        </div>
                        <div class="filter-group" style="margin: 0;">
                            <label for="filter-end-date">End Date</label>
                            <input type="date" id="filter-end-date" class="filter-input" onchange="loadAnalyticsData()">
                        </div>
                    </div>
                    <div class="quick-date-links" style="display: flex; gap: 0.5rem; font-size: 0.75rem; font-family: 'Outfit', sans-serif; flex-wrap: wrap;">
                        <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="setDateRange(30)">Last Month</span>
                        <span style="color: var(--text-muted);">|</span>
                        <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="setDateRange(90)">Last 3 Months</span>
                        <span style="color: var(--text-muted);">|</span>
                        <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="setDateRange(365)">Last Year</span>
                        <span style="color: var(--text-muted);">|</span>
                        <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="setDateRange(730)">Last 2 Years</span>
                        <span style="color: var(--text-muted);">|</span>
                        <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="setDateRange(null)">All Time</span>
                    </div>
                </div>
                <div class="filter-group" style="flex: 2; min-width: 250px;">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.35rem;">
                        <label style="margin: 0;">Select Players to Compare</label>
                        <div style="display: flex; gap: 0.5rem; font-size: 0.75rem; font-family: 'Outfit', sans-serif;">
                            <span style="color: var(--primary); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="selectAllPlayers(true)">Select All</span>
                            <span style="color: var(--text-muted);">|</span>
                            <span style="color: var(--text-muted); cursor: pointer; text-decoration: underline; font-weight: 500;" onclick="selectAllPlayers(false)">Clear All</span>
                        </div>
                    </div>
                    <div id="analytics-player-list" class="player-checkbox-list">
                        <div style="padding: 10px; color: var(--text-muted); font-size: 0.85rem;">Loading players...</div>
                    </div>
                </div>
                <div style="display: flex; gap: 0.5rem;">
                    <button class="btn-action btn-primary" onclick="loadAnalyticsData()" style="margin: 0;">Apply Filters</button>
                    <button class="btn-action btn-secondary" onclick="resetFilters()" style="margin: 0;">Reset</button>
                </div>
            </div>
        </div>

        <!-- Summary Cards -->
        <div class="stats-summary-row">
            <div class="summary-card custom-tooltip" style="cursor: help;">
                <div class="summary-card-title">Top Performer 🏆</div>
                <div id="summary-top-player" class="summary-card-value" style="color: var(--success);">--</div>
                <div id="summary-top-net" class="summary-card-desc">Net: $0</div>
                <span class="tooltip-text">The player with the highest cumulative net profit (total cashouts minus total buy-ins) across all tracked sessions.</span>
            </div>
            <div class="summary-card custom-tooltip" style="cursor: help;">
                <div class="summary-card-title">Lowest Performer 📉</div>
                <div id="summary-bottom-player" class="summary-card-value" style="color: var(--danger);">--</div>
                <div id="summary-bottom-net" class="summary-card-desc">Net: $0</div>
                <span class="tooltip-text">The player with the lowest cumulative net profit (largest overall loss) across all tracked sessions.</span>
            </div>
            <div class="summary-card">
                <div class="summary-card-title">Total Games Tracked</div>
                <div id="summary-total-sessions" class="summary-card-value">--</div>
                <div id="summary-total-players" class="summary-card-desc">0 unique players</div>
            </div>
            <div class="summary-card">
                <div class="summary-card-title">Total Action</div>
                <div id="summary-total-action" class="summary-card-value">--</div>
                <div class="summary-card-desc">Sum of buy-ins</div>
            </div>
        </div>

        <!-- Charts Grid -->
        <div class="analytics-main-grid">
            <div class="card">
                <h2>Cumulative Net Earnings Trajectory</h2>
                <div style="position: relative; height: 350px; width: 100%; margin-top: 1rem;">
                    <canvas id="cumulativeNetChart"></canvas>
                </div>
            </div>
            <div class="card">
                <h2>Win Rate Ranking</h2>
                <div style="position: relative; height: 350px; width: 100%; margin-top: 1rem;">
                    <canvas id="winRateChart"></canvas>
                </div>
            </div>
        </div>

        <!-- Leaderboard Table -->
        <div class="card full-width">
            <h2>Player Leaderboard</h2>
            <div class="stats-table-container">
                <table class="stats-table">
                    <thead>
                        <tr style="user-select: none;">
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('player_nickname')">Player Name <span id="sort-player_nickname"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('total_sessions')">Sessions <span id="sort-total_sessions"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('win_rate')">Win Rate <span id="sort-win_rate"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('avg_buy_in')">Avg Buy-in <span id="sort-avg_buy_in"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('total_buy_in')">Total Buy-in <span id="sort-total_buy_in"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('profit_per_session')">Profit / Session <span id="sort-profit_per_session"></span></th>
                            <th style="cursor: pointer; position: relative;" onclick="changeSort('total_net')">Net Earnings <span id="sort-total_net"></span></th>
                        </tr>
                    </thead>
                    <tbody id="leaderboard-table-body">
                        <tr>
                            <td colspan="7" style="text-align: center; padding: 20px; color: var(--text-muted);">
                                Loading data...
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>
        
        <!-- Database & Session History -->
        <div class="card full-width">
            <div style="display: flex; justify-content: space-between; align-items: center; cursor: pointer; user-select: none;" onclick="toggleCardCollapse('sessions-collapse-content', 'sessions-toggle-arrow')">
                <h2 style="margin: 0;">Database & Session History</h2>
                <span id="sessions-toggle-arrow" style="font-size: 1rem; color: var(--text-muted); transition: transform 0.2s;">▼ Expand</span>
            </div>
            <div id="sessions-collapse-content" style="margin-top: 1rem; overflow-x: auto; display: none;">
                <table class="stats-table" style="font-size: 0.9rem;">
                    <thead>
                        <tr>
                            <th style="text-align: left; padding: 10px;">Session Date</th>
                            <th style="text-align: left; padding: 10px;">Filename Reference</th>
                            <th style="text-align: center; padding: 10px; width: 140px;">Include in Stats</th>
                            <th style="text-align: right; padding: 10px; width: 120px;">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="sessions-table-body">
                        <tr>
                            <td colspan="4" style="text-align: center; padding: 20px; color: var(--text-muted);">
                                Loading sessions...
                            </td>
                        </tr>
                    </tbody>
                </table>
                
                <h3 style="margin: 2.5rem 0 1rem 0; font-size: 1.1rem; color: var(--text-color); display: flex; align-items: center; gap: 0.5rem; border-top: 1px solid rgba(255,255,255,0.08); padding-top: 2rem;">
                    <span>🗑️ Recently Deleted</span>
                    <span style="font-size: 0.8rem; color: var(--text-muted); font-weight: normal;">(Will be permanently purged after 30 days)</span>
                </h3>
                <table class="stats-table" style="font-size: 0.9rem;">
                    <thead>
                        <tr>
                            <th style="text-align: left; padding: 10px;">Session Date</th>
                            <th style="text-align: left; padding: 10px;">Filename Reference</th>
                            <th style="text-align: right; padding: 10px; width: 220px;">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="deleted-sessions-table-body">
                        <tr>
                            <td colspan="3" style="text-align: center; padding: 20px; color: var(--text-muted);">
                                No recently deleted sessions.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <script>
        let cumulativeNetChartInstance = null;
        let winRateChartInstance = null;
        let originalStatsData = null;
        let currentSortField = 'total_net';
        let currentSortAsc = false;

        function changeSort(field) {
            if (currentSortField === field) {
                currentSortAsc = !currentSortAsc;
            } else {
                currentSortField = field;
                currentSortAsc = (field === 'player_nickname') ? true : false; // Name defaults to ASC, numbers to DESC
            }
            if (originalStatsData) {
                updateAnalyticsUI(originalStatsData);
            }
        }

        function selectAllPlayers(checked) {
            const checkboxes = document.querySelectorAll('#analytics-player-list input[type="checkbox"]');
            checkboxes.forEach(cb => {
                cb.checked = checked;
            });
            updateChartsOnly();
        }

        function togglePlayerCheckbox(playerId) {
            const cb = document.querySelector(`#analytics-player-list input[type="checkbox"][value="${playerId}"]`);
            if (cb) {
                cb.checked = !cb.checked;
                updateChartsOnly();
            }
        }

        function resetFilters() {
            document.getElementById('filter-start-date').value = '';
            document.getElementById('filter-end-date').value = '';
            const checkboxes = document.querySelectorAll('#analytics-player-list input[type="checkbox"]');
            checkboxes.forEach((cb, idx) => {
                cb.checked = (idx < 5);
            });
            loadAnalyticsData();
        }

        function loadAnalyticsData() {
            const startDate = document.getElementById('filter-start-date').value;
            const endDate = document.getElementById('filter-end-date').value;
            
            let url = '/api/player-stats';
            const params = [];
            if (startDate) params.push(`start_date=${startDate}`);
            if (endDate) params.push(`end_date=${endDate}`);
            if (params.length > 0) {
                url += '?' + params.join('&');
            }
            
            fetch(url)
                .then(res => res.json())
                .then(data => {
                    const light = document.getElementById('db-health-light');
                    const text = document.getElementById('db-health-text');
                    
                    if (!data.success) {
                        console.error("Failed to load player stats:", data.error);
                        if (light && text) {
                            light.style.background = '#ef4444';
                            light.style.boxShadow = '0 0 10px #ef4444';
                            text.textContent = 'DB Error (' + (data.db_type || 'Unknown') + ')';
                        }
                        return;
                    }
                    
                    if (light && text) {
                        const isHealthy = data.db_healthy;
                        const dbType = data.db_type || 'Unknown';
                        if (isHealthy) {
                            light.style.background = '#10b981';
                            light.style.boxShadow = '0 0 10px #10b981';
                            text.textContent = 'DB Online (' + dbType + ')';
                        } else {
                            light.style.background = '#f59e0b';
                            light.style.boxShadow = '0 0 10px #f59e0b';
                            text.textContent = 'DB Offline (' + dbType + ')';
                        }
                    }
                    
                    originalStatsData = data;
                    populatePlayerCheckboxes(data.stats);
                    updateAnalyticsUI(data);
                })
                .catch(err => console.error("Error loading analytics:", err));
        }

        function populatePlayerCheckboxes(stats) {
            const listContainer = document.getElementById('analytics-player-list');
            const existingChecked = {};
            const checkboxes = listContainer.querySelectorAll('input[type="checkbox"]');
            if (checkboxes.length > 0) {
                checkboxes.forEach(cb => {
                    existingChecked[cb.value] = cb.checked;
                });
            } else {
                stats.slice(0, 5).forEach(s => {
                    existingChecked[s.player_id] = true;
                });
            }
            
            listContainer.innerHTML = '';
            if (stats.length === 0) {
                listContainer.innerHTML = '<div style="padding: 10px; color: var(--text-muted); font-size: 0.85rem;">No players found.</div>';
                return;
            }
            
            stats.forEach(s => {
                const label = document.createElement('label');
                label.className = 'player-checkbox-item';
                const isChecked = existingChecked[s.player_id] ? 'checked' : '';
                label.innerHTML = `
                    <input type="checkbox" value="${s.player_id}" data-name="${s.player_nickname}" ${isChecked} onchange="updateChartsOnly()">
                    <span>${s.player_nickname} (${s.total_sessions}g, ${s.total_net >= 0 ? '+' : ''}${s.total_net.toLocaleString()})</span>
                `;
                listContainer.appendChild(label);
            });
        }

        function updateChartsOnly() {
            if (originalStatsData) {
                updateAnalyticsUI(originalStatsData);
            }
        }

        const playerColors = [
            '#6366f1', '#10b981', '#06b6d4', '#f59e0b', '#ec4899', 
            '#8b5cf6', '#ef4444', '#14b8a6', '#3b82f6', '#a855f7', 
            '#22c55e', '#eab308'
        ];
        
        function getColorForIndex(idx) {
            return playerColors[idx % playerColors.length];
        }

        function updateAnalyticsUI(data) {
            const stats = data.stats;
            const history = data.history;
            const sessions = data.sessions;
            
            if (stats && stats.length > 0) {
                // Sort a copy of stats by net descending to identify actual top and lowest performers
                const sortedByNet = [...stats].sort((a, b) => b.total_net - a.total_net);
                const top = sortedByNet[0];
                const bottom = sortedByNet[sortedByNet.length - 1];
                
                document.getElementById('summary-top-player').innerHTML = `<span style="cursor: pointer; text-decoration: underline;" onclick="togglePlayerCheckbox('${top.player_id}')">${top.player_nickname}</span>`;
                document.getElementById('summary-top-net').innerHTML = `Net: <span style="color:var(--success); font-weight:600;">${top.total_net >= 0 ? '+' : ''}$${top.total_net.toLocaleString()}</span>`;
                
                document.getElementById('summary-bottom-player').innerHTML = `<span style="cursor: pointer; text-decoration: underline;" onclick="togglePlayerCheckbox('${bottom.player_id}')">${bottom.player_nickname}</span>`;
                document.getElementById('summary-bottom-net').innerHTML = `Net: <span style="color:var(--danger); font-weight:600;">${bottom.total_net >= 0 ? '+' : ''}$${bottom.total_net.toLocaleString()}</span>`;
            } else {
                document.getElementById('summary-top-player').textContent = '--';
                document.getElementById('summary-top-net').textContent = 'Net: $0';
                document.getElementById('summary-bottom-player').textContent = '--';
                document.getElementById('summary-bottom-net').textContent = 'Net: $0';
            }
            
            document.getElementById('summary-total-sessions').textContent = sessions.length;
            document.getElementById('summary-total-players').textContent = `${stats.length} unique players`;
            
            const totalAction = stats.reduce((sum, item) => sum + item.total_buy_in, 0);
            document.getElementById('summary-total-action').textContent = `$${totalAction.toLocaleString()}`;

            // Precompute win_rate and profit_per_session for sorting and displaying
            stats.forEach(s => {
                s.profit_per_session = s.total_sessions > 0 ? (s.total_net / s.total_sessions) : 0;
                s.win_rate = s.total_sessions > 0 ? ((s.win_count / s.total_sessions) * 100) : 0;
            });

            // Sort stats array dynamically
            stats.sort((a, b) => {
                let valA = a[currentSortField];
                let valB = b[currentSortField];
                if (typeof valA === 'string') {
                    return currentSortAsc ? valA.localeCompare(valB) : valB.localeCompare(valA);
                } else {
                    return currentSortAsc ? (valA - valB) : (valB - valA);
                }
            });

            // Update sort arrows/indicators in HTML headers
            const sortFields = ['player_nickname', 'total_sessions', 'win_rate', 'avg_buy_in', 'total_buy_in', 'profit_per_session', 'total_net'];
            sortFields.forEach(f => {
                const span = document.getElementById(`sort-${f}`);
                if (span) {
                    if (f === currentSortField) {
                        span.textContent = currentSortAsc ? ' ▲' : ' ▼';
                        span.style.color = 'var(--primary)';
                    } else {
                        span.textContent = ' ↕';
                        span.style.color = 'var(--text-muted)';
                    }
                }
            });

            const checkedBoxes = Array.from(document.querySelectorAll('#analytics-player-list input[type="checkbox"]:checked'));
            const selectedPlayerIds = checkedBoxes.map(cb => cb.value);

            const tbody = document.getElementById('leaderboard-table-body');
            tbody.innerHTML = '';
            if (stats.length === 0) {
                tbody.innerHTML = '<tr><td colspan="7" style="text-align: center; padding: 20px; color: var(--text-muted);">No records found.</td></tr>';
            } else {
                stats.forEach(s => {
                    const isChecked = selectedPlayerIds.includes(s.player_id);
                    const tr = document.createElement('tr');
                    if (isChecked) {
                        tr.className = 'table-row-selected';
                    }
                    const netClass = s.total_net >= 0 ? 'badge-positive' : 'badge-negative';
                    const profitClass = s.profit_per_session >= 0 ? 'badge-positive' : 'badge-negative';
                    
                    let tooltipText = `<strong style="color:var(--primary); font-weight:600; display:block; margin-top:2px;">Click to toggle comparison</strong>`;
                    if (s.aliases && s.aliases.length > 0) {
                        const filtered = s.aliases.filter(a => a !== s.player_nickname);
                        if (filtered.length > 0) {
                            tooltipText = `Aliases: ${filtered.join(', ')}` + '<hr style="border-top:1px solid #475569; margin:6px 0;"/>' + tooltipText;
                        }
                    }
                    
                    const nameHtml = `
                        <div class="custom-tooltip" style="cursor: pointer;" onclick="togglePlayerCheckbox('${s.player_id}')">
                            <div style="font-weight: 600; text-decoration: underline dotted var(--text-muted); display: inline-block;">${s.player_nickname}</div>
                            <span class="tooltip-text">${tooltipText}</span>
                        </div>
                    `;
                    
                    tr.innerHTML = `
                        <td style="padding: 12px 8px; vertical-align: middle;">
                            ${nameHtml}
                        </td>
                        <td>${s.total_sessions}</td>
                        <td>${s.win_rate.toFixed(0)}%</td>
                        <td>$${Math.round(s.avg_buy_in).toLocaleString()}</td>
                        <td>$${s.total_buy_in.toLocaleString()}</td>
                        <td><span class="${profitClass}">${s.profit_per_session >= 0 ? '+' : ''}$${s.profit_per_session.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</span></td>
                        <td><span class="${netClass}">${s.total_net >= 0 ? '+' : ''}$${s.total_net.toLocaleString()}</span></td>
                    `;
                    tbody.appendChild(tr);
                });
            }

            const selectedPlayerNames = checkedBoxes.map(cb => cb.getAttribute('data-name'));
            const sessionDates = sessions.map(s => s.date).reverse(); // Order chronological for chart
            
            const datasets = [];
            selectedPlayerIds.forEach((pid, idx) => {
                const name = selectedPlayerNames[idx];
                const color = getColorForIndex(idx);
                const dataPoints = [0];
                let runningSum = 0;
                
                sessionDates.forEach(date => {
                    const sessionRecord = history.find(h => h.player_id === pid && h.ledger_date === date);
                    if (sessionRecord) {
                        runningSum += sessionRecord.net;
                    }
                    dataPoints.push(runningSum);
                });
                
                datasets.push({
                    label: name,
                    data: dataPoints,
                    borderColor: color,
                    backgroundColor: color + '15',
                    borderWidth: 2.5,
                    tension: 0.15,
                    pointRadius: sessionDates.length > 50 ? 0 : 3.5,
                    pointHoverRadius: 6,
                    fill: false
                });
            });
            
            const chartLabels = ['Start', ...sessionDates];
            
            if (cumulativeNetChartInstance) {
                cumulativeNetChartInstance.destroy();
            }
            
            const ctxLine = document.getElementById('cumulativeNetChart').getContext('2d');
            cumulativeNetChartInstance = new Chart(ctxLine, {
                type: 'line',
                data: {
                    labels: chartLabels,
                    datasets: datasets
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: {
                            grid: { color: 'rgba(255,255,255,0.03)' },
                            ticks: { color: '#94a3b8', maxTicksLimit: 12, font: { family: 'Outfit' } }
                        },
                        y: {
                            grid: { color: 'rgba(255,255,255,0.03)' },
                            ticks: { 
                                color: '#94a3b8',
                                font: { family: 'Outfit' },
                                callback: function(val) {
                                    return (val >= 0 ? '+$' : '-$') + Math.abs(val).toLocaleString();
                                }
                            }
                        }
                    },
                    plugins: {
                        legend: {
                            labels: { color: '#e2e8f0', boxWidth: 12, font: { family: 'Outfit' } },
                            position: 'top'
                        },
                        tooltip: {
                            callbacks: {
                                label: function(context) {
                                    let label = context.dataset.label || '';
                                    if (label) label += ': ';
                                    const val = context.parsed.y;
                                    label += (val >= 0 ? '+$' : '-$') + Math.abs(val).toLocaleString();
                                    return label;
                                }
                            }
                        }
                    }
                }
            });

            const barLabels = [];
            const winRates = [];
            const barColors = [];
            const playersToBar = stats.filter(s => selectedPlayerIds.length === 0 || selectedPlayerIds.includes(s.player_id));
            
            playersToBar.forEach((p, idx) => {
                barLabels.push(p.player_nickname);
                const wr = ((p.win_count / p.total_sessions) * 100);
                winRates.push(parseFloat(wr.toFixed(1)));
                barColors.push(getColorForIndex(idx));
            });

            if (winRateChartInstance) {
                winRateChartInstance.destroy();
            }

            const ctxBar = document.getElementById('winRateChart').getContext('2d');
            winRateChartInstance = new Chart(ctxBar, {
                type: 'bar',
                data: {
                    labels: barLabels,
                    datasets: [{
                        label: 'Win Rate (%)',
                        data: winRates,
                        backgroundColor: barColors.map(c => c + '30'),
                        borderColor: barColors,
                        borderWidth: 1.5,
                        borderRadius: 4
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: {
                            grid: { display: false },
                            ticks: { color: '#94a3b8', font: { family: 'Outfit' } }
                        },
                        y: {
                            grid: { color: 'rgba(255,255,255,0.03)' },
                            ticks: { color: '#94a3b8', font: { family: 'Outfit' } },
                            min: 0,
                            max: 100
                        }
                    },
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            callbacks: {
                                label: function(context) {
                                    return context.parsed.y + '% Win Rate';
                                }
                            }
                        }
                    }
                }
            });

            // Render database sessions list
            const sessionsBody = document.getElementById('sessions-table-body');
            sessionsBody.innerHTML = '';
            
            const activeSessions = [];
            const deletedSessions = [];
            
            if (data.sessions && data.sessions.length > 0) {
                data.sessions.forEach(sess => {
                    if (sess.deleted_at === null || sess.deleted_at === undefined) {
                        activeSessions.push(sess);
                    } else {
                        deletedSessions.push(sess);
                    }
                });
            }

            if (activeSessions.length > 0) {
                activeSessions.forEach(sess => {
                    const tr = document.createElement('tr');
                    tr.style.cursor = 'pointer';
                    tr.onmouseover = () => { tr.style.backgroundColor = 'rgba(255, 255, 255, 0.02)'; };
                    tr.onmouseout = () => { tr.style.backgroundColor = 'transparent'; };
                    
                    const dateTd = document.createElement('td');
                    dateTd.style.padding = '12px 10px';
                    dateTd.style.fontWeight = '600';
                    dateTd.textContent = sess.date;
                    
                    const fileTd = document.createElement('td');
                    fileTd.style.padding = '12px 10px';
                    fileTd.style.fontFamily = 'JetBrains Mono, monospace';
                    fileTd.style.fontSize = '0.8rem';
                    fileTd.style.color = 'var(--text-muted)';
                    fileTd.textContent = sess.filename || '--';
                    
                    const actionTd = document.createElement('td');
                    actionTd.style.padding = '12px 10px';
                    actionTd.style.textAlign = 'right';
                    
                    const delBtn = document.createElement('button');
                    delBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.1)';
                    delBtn.style.color = 'var(--danger)';
                    delBtn.style.border = '1px solid rgba(239, 68, 68, 0.2)';
                    delBtn.style.padding = '5px 10px';
                    delBtn.style.fontSize = '0.75rem';
                    delBtn.style.borderRadius = '6px';
                    delBtn.style.cursor = 'pointer';
                    delBtn.style.fontWeight = '600';
                    delBtn.style.margin = '0';
                    delBtn.style.transition = 'all 0.2s';
                    delBtn.textContent = 'Delete 🗑️';
                    delBtn.onmouseover = () => {
                        delBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.2)';
                    };
                    delBtn.onmouseout = () => {
                        delBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.1)';
                    };
                    delBtn.onclick = () => deleteSession(sess.date);
                    
                    const includeTd = document.createElement('td');
                    includeTd.style.padding = '12px 10px';
                    includeTd.style.textAlign = 'center';
                    
                    // Create OS X style toggle switch
                    const switchLabel = document.createElement('label');
                    switchLabel.className = 'switch';
                    switchLabel.onclick = (e) => e.stopPropagation(); // Prevent tr.onclick from running when clicking label directly
                    
                    const chk = document.createElement('input');
                    chk.type = 'checkbox';
                    chk.checked = !sess.excluded;
                    chk.onclick = (e) => e.stopPropagation(); // Prevent tr.onclick when clicking input
                    chk.onchange = () => toggleSessionExclude(sess.date, !chk.checked);
                    
                    const sliderSpan = document.createElement('span');
                    sliderSpan.className = 'slider';
                    
                    switchLabel.appendChild(chk);
                    switchLabel.appendChild(sliderSpan);
                    includeTd.appendChild(switchLabel);
                    
                    // Entire row click toggles
                    tr.onclick = (e) => {
                        if (e.target.closest('button')) return;
                        const targetChecked = !chk.checked;
                        chk.checked = targetChecked;
                        toggleSessionExclude(sess.date, !targetChecked);
                    };
                    
                    actionTd.appendChild(delBtn);
                    tr.appendChild(dateTd);
                    tr.appendChild(fileTd);
                    tr.appendChild(includeTd);
                    tr.appendChild(actionTd);
                    sessionsBody.appendChild(tr);
                });
            } else {
                sessionsBody.innerHTML = `<tr><td colspan="4" style="text-align: center; padding: 20px; color: var(--text-muted);">No sessions in database.</td></tr>`;
            }

            // Render soft-deleted sessions list
            const deletedBody = document.getElementById('deleted-sessions-table-body');
            deletedBody.innerHTML = '';
            if (deletedSessions.length > 0) {
                deletedSessions.forEach(sess => {
                    const tr = document.createElement('tr');
                    
                    const dateTd = document.createElement('td');
                    dateTd.style.padding = '12px 10px';
                    dateTd.style.fontWeight = '600';
                    dateTd.textContent = sess.date;
                    
                    const fileTd = document.createElement('td');
                    fileTd.style.padding = '12px 10px';
                    fileTd.style.fontFamily = 'JetBrains Mono, monospace';
                    fileTd.style.fontSize = '0.8rem';
                    fileTd.style.color = 'var(--text-muted)';
                    fileTd.textContent = sess.filename || '--';
                    
                    const actionTd = document.createElement('td');
                    actionTd.style.padding = '12px 10px';
                    actionTd.style.textAlign = 'right';
                    
                    // Restore Button
                    const restoreBtn = document.createElement('button');
                    restoreBtn.style.backgroundColor = 'rgba(16, 185, 129, 0.1)';
                    restoreBtn.style.color = '#10b981';
                    restoreBtn.style.border = '1px solid rgba(16, 185, 129, 0.2)';
                    restoreBtn.style.padding = '5px 10px';
                    restoreBtn.style.fontSize = '0.75rem';
                    restoreBtn.style.borderRadius = '6px';
                    restoreBtn.style.cursor = 'pointer';
                    restoreBtn.style.fontWeight = '600';
                    restoreBtn.style.marginRight = '8px';
                    restoreBtn.style.transition = 'all 0.2s';
                    restoreBtn.textContent = 'Restore ↩️';
                    restoreBtn.onmouseover = () => { restoreBtn.style.backgroundColor = 'rgba(16, 185, 129, 0.2)'; };
                    restoreBtn.onmouseout = () => { restoreBtn.style.backgroundColor = 'rgba(16, 185, 129, 0.1)'; };
                    restoreBtn.onclick = () => restoreSession(sess.date);
                    
                    // Purge Now Button
                    const purgeBtn = document.createElement('button');
                    purgeBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.1)';
                    purgeBtn.style.color = 'var(--danger)';
                    purgeBtn.style.border = '1px solid rgba(239, 68, 68, 0.2)';
                    purgeBtn.style.padding = '5px 10px';
                    purgeBtn.style.fontSize = '0.75rem';
                    purgeBtn.style.borderRadius = '6px';
                    purgeBtn.style.cursor = 'pointer';
                    purgeBtn.style.fontWeight = '600';
                    purgeBtn.style.margin = '0';
                    purgeBtn.style.transition = 'all 0.2s';
                    purgeBtn.textContent = 'Purge 💀';
                    purgeBtn.onmouseover = () => { purgeBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.2)'; };
                    purgeBtn.onmouseout = () => { purgeBtn.style.backgroundColor = 'rgba(239, 68, 68, 0.1)'; };
                    purgeBtn.onclick = () => purgeSession(sess.date);
                    
                    actionTd.appendChild(restoreBtn);
                    actionTd.appendChild(purgeBtn);
                    tr.appendChild(dateTd);
                    tr.appendChild(fileTd);
                    tr.appendChild(actionTd);
                    deletedBody.appendChild(tr);
                });
            } else {
                deletedBody.innerHTML = `<tr><td colspan="3" style="text-align: center; padding: 20px; color: var(--text-muted);">No recently deleted sessions.</td></tr>`;
            }
        }

        function deleteSession(date) {
            if (confirm(`Are you sure you want to delete the session on ${date}? It will be moved to the 'Recently Deleted' queue for 30 days and excluded from stats. You can restore it anytime.`)) {
                fetch(`/api/delete-session?date=${date}`)
                    .then(res => res.json())
                    .then(res => {
                        if (res.success) {
                            loadAnalyticsData();
                        } else {
                            alert(`Failed to delete session: ${res.error}`);
                        }
                    })
                    .catch(err => {
                        console.error("Error deleting session:", err);
                        alert("Error deleting session.");
                    });
            }
        }

        function restoreSession(date) {
            fetch(`/api/restore-session?date=${date}`)
                .then(res => res.json())
                .then(res => {
                    if (res.success) {
                        loadAnalyticsData();
                    } else {
                        alert(`Failed to restore session: ${res.error}`);
                    }
                })
                .catch(err => {
                    console.error("Error restoring session:", err);
                    alert("Error restoring session.");
                });
        }

        function purgeSession(date) {
            if (confirm(`Are you sure you want to PERMANENTLY delete the session on ${date} and all associated player statistics? This action is IRREVERSIBLE and overrides the 30-day safety net.`)) {
                fetch(`/api/purge-session?date=${date}`)
                    .then(res => res.json())
                    .then(res => {
                        if (res.success) {
                            loadAnalyticsData();
                        } else {
                            alert(`Failed to purge session: ${res.error}`);
                        }
                    })
                    .catch(err => {
                        console.error("Error purging session:", err);
                        alert("Error purging session.");
                    });
            }
        }
        
        function toggleSessionExclude(date, excluded) {
            fetch(`/api/toggle-session-exclude?date=${date}&excluded=${excluded}`)
                .then(res => res.json())
                .then(res => {
                    if (res.success) {
                        loadAnalyticsData();
                    } else {
                        alert(`Failed to toggle session stats inclusion: ${res.error}`);
                    }
                })
                .catch(err => {
                    console.error("Error toggling session include:", err);
                    alert("Error toggling session stats inclusion.");
                });
        }
        
        function toggleCardCollapse(contentId, arrowId) {
            const content = document.getElementById(contentId);
            const arrow = document.getElementById(arrowId);
            if (content.style.display === 'none') {
                content.style.display = 'block';
                arrow.textContent = '▲ Collapse';
            } else {
                content.style.display = 'none';
                arrow.textContent = '▼ Expand';
            }
        }

        function setDateRange(days) {
            const end = new Date();
            let start = null;
            if (days !== null) {
                start = new Date();
                start.setDate(end.getDate() - days);
            }
            
            const formatDate = (date) => {
                if (!date) return '';
                const y = date.getFullYear();
                const m = String(date.getMonth() + 1).padStart(2, '0');
                const d = String(date.getDate()).padStart(2, '0');
                return `${y}-${m}-${d}`;
            };
            
            document.getElementById('filter-start-date').value = formatDate(start);
            document.getElementById('filter-end-date').value = formatDate(end);
            
            loadAnalyticsData();
        }

        window.addEventListener('DOMContentLoaded', () => {
            loadAnalyticsData();
        });
    </script>
</body>
</html>
"""

    def get_html_dashboard(self):
        import os
        import hashlib
        import datetime
        admin_pin = os.getenv("ADMIN_PIN", "").strip()
        pin_hash = ""
        if admin_pin:
            pin_hash = hashlib.sha256(admin_pin.encode("utf-8")).hexdigest()

        try:
            mtime = os.path.getmtime(__file__)
            deploy_dt_utc = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc)
            try:
                import zoneinfo
                la_tz = zoneinfo.ZoneInfo("America/Los_Angeles")
                deploy_dt_la = deploy_dt_utc.astimezone(la_tz)
                timezone_suffix = " PDT" if deploy_dt_la.dst() else " PST"
                deploy_str = deploy_dt_la.strftime("%Y-%m-%d %H:%M:%S") + timezone_suffix
            except Exception:
                deploy_str = deploy_dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            version_str = f"v{deploy_dt_utc.strftime('%Y.%m.%d.%H%M')}"
        except Exception:
            deploy_str = "Unknown"
            version_str = "vUnknown"
            
        html = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Poker Now Control Panel</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-color: #0b0f19;
            --card-bg: rgba(22, 28, 45, 0.7);
            --border-color: rgba(255, 255, 255, 0.08);
            --text-color: #e2e8f0;
            --text-muted: #94a3b8;
            --primary: #4f46e5;
            --primary-hover: #6366f1;
            --success: #10b981;
            --danger: #ef4444;
            --glow: 0 0 20px rgba(79, 70, 229, 0.15);
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: 'Outfit', sans-serif;
            background-color: var(--bg-color);
            background-image: 
                radial-gradient(at 0% 0%, rgba(31, 41, 55, 0.3) 0, transparent 50%),
                radial-gradient(at 50% 0%, rgba(79, 70, 229, 0.05) 0, transparent 50%);
            color: var(--text-color);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            padding: 2rem 1rem;
        }

        .container {
            width: 100%;
            max-width: 900px;
            display: flex;
            flex-direction: column;
            gap: 2rem;
        }

        header {
            text-align: center;
            padding-bottom: 1rem;
            border-bottom: 1px solid var(--border-color);
        }

        h1 {
            font-size: 2.2rem;
            font-weight: 800;
            letter-spacing: -0.05em;
            background: linear-gradient(135deg, #fff 0%, #a5b4fc 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            margin-bottom: 0.5rem;
        }

        .subtitle {
            color: var(--text-muted);
            font-size: 1rem;
        }

        .dashboard-grid {
            display: grid;
            grid-template-columns: 1fr;
            gap: 1.5rem;
        }

        @media (min-width: 768px) {
            .dashboard-grid {
                grid-template-columns: 1fr 1fr;
            }
            .full-width {
                grid-column: span 2;
            }
        }

        .card {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            padding: 1.5rem;
            backdrop-filter: blur(12px);
            box-shadow: 0 4px 30px rgba(0, 0, 0, 0.2);
            transition: transform 0.2s ease, box-shadow 0.2s ease;
        }

        .card:hover {
            transform: translateY(-2px);
            box-shadow: var(--glow);
            border-color: rgba(79, 70, 229, 0.3);
        }

        .copyable-badge {
            background: rgba(79, 70, 229, 0.2);
            border: 1px solid rgba(79, 70, 229, 0.4);
            color: #a5b4fc;
            padding: 0.1rem 0.4rem;
            border-radius: 4px;
            font-family: monospace;
            cursor: pointer;
            font-weight: bold;
            display: inline-flex;
            align-items: center;
            gap: 0.25rem;
            transition: background 0.2s, border-color 0.2s;
        }
        .copyable-badge:hover {
            background: rgba(79, 70, 229, 0.4);
            border-color: rgba(79, 70, 229, 0.6);
        }

        h2 {
            font-size: 1.25rem;
            font-weight: 600;
            margin-bottom: 1rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .status-badge {
            font-size: 0.75rem;
            padding: 0.25rem 0.6rem;
            border-radius: 20px;
            font-weight: 600;
            text-transform: uppercase;
        }

        .status-idle {
            background-color: rgba(148, 163, 184, 0.15);
            color: var(--text-muted);
            border: 1px solid rgba(148, 163, 184, 0.2);
        }

        .status-running {
            background-color: rgba(16, 185, 129, 0.15);
            color: var(--success);
            border: 1px solid rgba(16, 185, 129, 0.2);
            animation: pulse 1.5s infinite;
        }

        .status-warning {
            background-color: rgba(245, 158, 11, 0.2);
            color: #f59e0b;
            border: 1px solid rgba(245, 158, 11, 0.4);
            animation: pulse 1.5s infinite;
        }

        @keyframes pulse {
            0% { opacity: 0.6; }
            50% { opacity: 1; }
            100% { opacity: 0.6; }
        }

        .btn {
            display: block;
            width: 100%;
            padding: 0.8rem 1.5rem;
            font-size: 1rem;
            font-weight: 600;
            color: #fff;
            background: linear-gradient(135deg, var(--primary) 0%, #312e81 100%);
            border: none;
            border-radius: 8px;
            cursor: pointer;
            transition: all 0.2s ease;
            text-align: center;
            margin-top: 1rem;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }

        .btn:hover {
            background: linear-gradient(135deg, var(--primary-hover) 0%, var(--primary) 100%);
            transform: translateY(-1px);
        }

        .btn:disabled {
            background: #1e293b;
            color: var(--text-muted);
            cursor: not-allowed;
            transform: none;
            box-shadow: none;
        }

        .games-list {
            display: flex;
            flex-direction: column;
            gap: 0.75rem;
            margin-top: 0.5rem;
        }

        .game-item {
            background: rgba(255, 255, 255, 0.03);
            border: 1px solid rgba(255, 255, 255, 0.05);
            border-radius: 8px;
            padding: 0.75rem 1rem;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .game-title {
            font-weight: 600;
            font-size: 0.95rem;
        }

        .game-link {
            font-size: 0.85rem;
            color: var(--primary-hover);
            text-decoration: none;
            border: 1px solid rgba(99, 102, 241, 0.2);
            padding: 0.25rem 0.6rem;
            border-radius: 4px;
            transition: all 0.2s;
        }

        .game-link:hover {
            background: rgba(99, 102, 241, 0.1);
            border-color: var(--primary-hover);
        }

        .console-container {
            margin-top: 1rem;
            position: relative;
        }

        .console-header {
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-bottom: 0.25rem;
            font-weight: 600;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .copy-btn {
            font-size: 0.72rem;
            color: var(--text-muted);
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid rgba(255, 255, 255, 0.08);
            padding: 0.2rem 0.6rem;
            border-radius: 4px;
            cursor: pointer;
            transition: all 0.2s ease;
            font-family: 'Outfit', sans-serif;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.02em;
        }

        .copy-btn:hover {
            background: rgba(99, 102, 241, 0.15);
            border-color: var(--primary-hover);
            color: #fff;
        }

        pre {
            font-family: 'JetBrains Mono', monospace;
            font-size: 0.8rem;
            background: #020617;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 1rem;
            max-height: 250px;
            overflow-y: auto;
            white-space: pre-wrap;
            word-break: break-all;
            color: #34d399;
        }

        .error-log pre {
            color: #f87171;
        }
        
        .no-games {
            color: var(--text-muted);
            font-style: italic;
            text-align: center;
            padding: 1rem 0;
            font-size: 0.95rem;
        }

        .badge {
            font-size: 0.7rem;
            padding: 0.15rem 0.4rem;
            border-radius: 4px;
            font-weight: 700;
            text-transform: uppercase;
            margin-left: 0.5rem;
            display: inline-block;
        }

        .badge-active {
            background-color: rgba(239, 68, 68, 0.2);
            color: #f87171;
            border: 1px solid rgba(239, 68, 68, 0.4);
        }

        .badge-stale {
            background-color: rgba(148, 163, 184, 0.15);
            color: var(--text-muted);
            border: 1px solid rgba(148, 163, 184, 0.3);
        }

        .badge-success {
            background-color: rgba(16, 185, 129, 0.15);
            color: var(--success);
            border: 1px solid rgba(16, 185, 129, 0.3);
        }

        .log-meta {
            font-size: 0.75rem;
            color: var(--text-muted);
            font-weight: normal;
            margin-left: auto;
            margin-right: 1rem;
        }

        .stale-log-box {
            opacity: 0.45;
            transition: opacity 0.25s ease;
        }

        .stale-log-box:hover {
            opacity: 1.0;
        }

        /* Schedule Editor & Adhoc Panel Styles */
        .collapsible-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            cursor: pointer;
            padding: 1rem 0;
            user-select: none;
        }

        .collapsible-header::after {
            content: "▼";
            font-size: 0.8rem;
            color: var(--text-muted);
            transition: transform 0.2s ease;
        }

        .collapsible-header.active::after {
            transform: rotate(180deg);
        }

        .collapsible-content {
            display: none;
            padding-top: 1rem;
            border-top: 1px solid var(--border-color);
            margin-top: 0.5rem;
        }

        .schedule-grid {
            display: grid;
            grid-template-columns: 1fr;
            gap: 1.5rem;
        }

        @media (min-width: 768px) {
            .schedule-grid {
                grid-template-columns: 1fr 1fr;
            }
        }

        .day-panel {
            background: rgba(255, 255, 255, 0.02);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 1rem;
        }

        .day-title {
            font-size: 1rem;
            font-weight: 600;
            text-transform: capitalize;
            margin-bottom: 0.75rem;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
            padding-bottom: 0.4rem;
        }

        .day-games {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        .game-row {
            display: flex;
            gap: 0.4rem;
            align-items: center;
        }

        .input-small {
            background: #020617;
            border: 1px solid var(--border-color);
            border-radius: 4px;
            color: #fff;
            padding: 0.3rem 0.5rem;
            font-size: 0.85rem;
            font-family: inherit;
        }

        select.input-small {
            cursor: pointer;
        }

        .input-stakes {
            width: 70px;
        }

        .btn-icon {
            background: none;
            border: none;
            color: var(--text-muted);
            cursor: pointer;
            font-size: 1rem;
            padding: 0.2rem;
            border-radius: 4px;
            transition: color 0.2s, background-color 0.2s;
        }

        .btn-icon:hover {
            color: var(--danger);
            background-color: rgba(239, 68, 68, 0.1);
        }

        .btn-reorder {
            background: none;
            border: none;
            color: var(--text-muted);
            cursor: pointer;
            font-size: 0.85rem;
            padding: 0.2rem 0.35rem;
            border-radius: 4px;
            transition: color 0.2s, background-color 0.2s;
        }

        .btn-reorder:hover {
            color: var(--primary-hover) !important;
            background-color: rgba(99, 102, 241, 0.1) !important;
        }

        .btn-add-game {
            display: block;
            width: 100%;
            background: rgba(255, 255, 255, 0.04);
            border: 1px dashed var(--border-color);
            border-radius: 6px;
            color: var(--text-muted);
            padding: 0.4rem;
            font-size: 0.8rem;
            cursor: pointer;
            text-align: center;
            transition: all 0.2s;
            margin-top: 0.5rem;
            font-weight: 600;
        }

        .btn-add-game:hover {
            border-color: var(--primary-hover);
            color: #fff;
            background: rgba(79, 70, 229, 0.1);
        }

        /* Adhoc form styling */
        .adhoc-builder {
            display: flex;
            flex-direction: column;
            gap: 1rem;
        }

        .adhoc-tables {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        .btn-save-container {
            display: flex;
            justify-content: flex-end;
            gap: 1rem;
            margin-top: 1.5rem;
        }

        .btn-action {
            padding: 0.5rem 1rem;
            font-size: 0.9rem;
            font-weight: 600;
            border-radius: 6px;
            cursor: pointer;
            border: none;
            transition: all 0.2s;
        }

        .btn-primary {
            background: var(--primary);
            color: #fff;
        }

        .btn-primary:hover {
            background: var(--primary-hover);
        }

        .btn-secondary {
            background: rgba(255,255,255,0.08);
            color: var(--text-color);
            border: 1px solid var(--border-color);
        }

        .btn-secondary:hover {
            background: rgba(255,255,255,0.15);
        }

        /* Banner Styles */
        .banner {
            width: 100%;
            padding: 0.8rem 1rem;
            border-radius: 8px;
            font-weight: 600;
            font-size: 0.95rem;
            margin-bottom: 1.5rem;
            text-align: center;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 0.5rem;
        }

        .banner-warning {
            background-color: rgba(245, 158, 11, 0.15);
            color: #fbbf24;
            border: 1px solid rgba(245, 158, 11, 0.3);
            box-shadow: 0 0 15px rgba(245, 158, 11, 0.08);
        }

        .banner-info {
            background-color: rgba(79, 70, 229, 0.15);
            color: #a5b4fc;
            border: 1px solid rgba(79, 70, 229, 0.3);
            box-shadow: 0 0 15px rgba(79, 70, 229, 0.08);
        }
        
        .admin-locked .admin-only {
            display: none !important;
        }
    </style>
</head>
<body>
    <div class="container">
        <header style="position: relative;">
            <h1>Poker Now Control Panel</h1>
            <p class="subtitle">Tailscale Secure Remote Management</p>
            <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 0.5rem; display: flex; justify-content: center; gap: 1rem;">
                <span>Deployed: <strong style="color: var(--text-color);">{{DEPLOY_STR}}</strong></span>
                <span>Version: <strong style="font-family: 'JetBrains Mono', monospace; color: #a5b4fc;">{{VERSION_STR}}</strong></span>
            </div>
            <div id="server-timestamp" style="font-family: 'JetBrains Mono', monospace; font-size: 1.05rem; color: #10b981; margin-top: 0.75rem; text-shadow: 0 0 10px rgba(16, 185, 129, 0.3); font-weight: bold;">Loading system time...</div>
            <div style="position: absolute; right: 0; top: 1.25rem; display: flex; align-items: center; gap: 0.6rem;">
                <a href="/analytics" id="btn-header-stats" class="admin-stats-link" style="display: none; background: rgba(79, 70, 229, 0.2); border: 1px solid rgba(99, 102, 241, 0.5); color: #a5b4fc; font-size: 0.8rem; padding: 0.4rem 0.8rem; text-decoration: none; border-radius: 4px; font-weight: 600; transition: all 0.2s;" onmouseover="this.style.background='rgba(79, 70, 229, 0.35)'" onmouseout="this.style.background='rgba(79, 70, 229, 0.2)'">📊 Stats Database</a>
                <button id="btn-restart-server" class="btn" style="width: auto; background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.4); color: #fca5a5; font-size: 0.8rem; padding: 0.4rem 0.8rem; margin: 0; cursor: pointer; border-radius: 4px; transition: all 0.2s;" onclick="restartServer()">Restart Server</button>
            </div>
        </header>

        <div id="skip-schedule-banner" class="banner banner-warning" style="display: none;">
            🛑 Automatic schedule run has been manually skipped for tonight!
        </div>

        <div id="draft-banner" class="banner banner-info" style="display: none;">
            <span>📧 Pending email draft: <strong id="draft-subject" style="color: #fff;"></strong></span>
            <div style="margin-left: auto; display: flex; gap: 0.5rem;">
                <button class="btn-action btn-secondary" style="font-size: 0.8rem; padding: 0.3rem 0.6rem; margin: 0;" onclick="discardDraft()">Discard</button>
                <button class="btn-action btn-primary" style="font-size: 0.8rem; padding: 0.3rem 0.6rem; margin: 0; background: var(--success);" onclick="approveDraft()">Send Email Now</button>
            </div>
        </div>

        <div class="dashboard-grid">
            <!-- Diagnostic Card -->
            <div id="diagnostic-card" class="card full-width" style="display: none;">
                <h2 id="diag-title" style="display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; width: 100%;">
                    <span>Diagnostic Advisor</span>
                </h2>
                
                <!-- Active Diagnosis / Current Status -->
                <div id="diag-active-container" style="margin-bottom: 1.5rem; padding: 1rem; border-radius: 12px; border: 1px solid rgba(255,255,255,0.05); background: rgba(0,0,0,0.15);">
                    <div id="diag-active-header" style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.75rem;">
                        <span id="diag-active-status" style="font-weight: 700; font-size: 1.05rem;">Checking system logs...</span>
                        <span id="diag-active-meta" style="font-size: 0.8rem; color: var(--text-muted);"></span>
                    </div>
                    <p id="diag-explanation" style="margin-bottom: 1rem; line-height: 1.5; font-size: 0.95rem;"></p>
                    <div id="diag-steps-container" style="background: rgba(0,0,0,0.25); padding: 1rem; border-radius: 8px; border: 1px solid rgba(255,255,255,0.05);">
                        <div style="font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); margin-bottom: 0.5rem; font-weight: 600;">Recommended Steps to Resolve:</div>
                        <ul id="diag-steps" style="list-style-position: inside; display: flex; flex-direction: column; gap: 0.5rem; font-size: 0.9rem; line-height: 1.4;">
                        </ul>
                    </div>
                    <div id="diag-active-action-container" style="margin-top: 1rem; display: flex; justify-content: flex-end;">
                        <button id="btn-acknowledge-active" class="btn-action btn-primary" style="font-size: 0.8rem; padding: 0.35rem 0.75rem; margin: 0; background: var(--primary);" onclick="">Acknowledge Issue</button>
                    </div>
                </div>

                <!-- Diagnostics History -->
                <div id="diag-history-container" style="border-top: 1px solid rgba(255,255,255,0.08); padding-top: 1.25rem;">
                    <div style="font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); margin-bottom: 0.75rem; font-weight: 600;">Recent Diagnostic History (Last 3 runs):</div>
                    <div id="diag-history-list" style="display: flex; flex-direction: column; gap: 0.75rem;">
                        <!-- Filled by JS -->
                    </div>
                </div>
            </div>

            <!-- Game Announcer Card -->
            <div class="card">
                <h2>
                    <span>Game Announcer</span>
                    <span id="announcer-badge" class="status-badge status-idle">Idle</span>
                </h2>
                <p class="subtitle">Launches room creations & sends email announcements based on today's schedule config.</p>
                <div style="display: flex; align-items: center; gap: 0.4rem; margin-top: 0.75rem; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.5rem;">
                    <input type="checkbox" id="chk-announcer-test" style="cursor: pointer;">
                    <label for="chk-announcer-test" style="cursor: pointer;" title="Simulates a run in memory with dummy data, skipping browser table creation, email, and discord notifications.">Run in TEST mode (Simulated run only, no real tables or notifications)</label>
                </div>
                <div style="display: flex; align-items: center; gap: 0.4rem; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.5rem;">
                    <input type="checkbox" id="chk-announcer-draft" style="cursor: pointer;">
                    <label for="chk-announcer-draft" style="cursor: pointer;">Draft email only (requires approval)</label>
                </div>
                <div style="display: flex; align-items: center; gap: 0.4rem; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.75rem;">
                    <label for="sel-announcer-day" style="font-weight: 600;">Schedule Day:</label>
                    <select id="sel-announcer-day" style="background: rgba(0,0,0,0.25); color: #fff; border: 1px solid var(--border-color); padding: 0.3rem 0.5rem; border-radius: 4px; cursor: pointer; outline: none;">
                        <option value="">Detect Automatically (Today)</option>
                        <option value="tomorrow">Tomorrow's Schedule</option>
                        <option value="monday">Monday</option>
                        <option value="wednesday">Wednesday</option>
                        <option value="friday">Friday</option>
                        <option value="saturday">Saturday</option>
                    </select>
                </div>
                <!-- Live Turnstile & Setup Progress Banner -->
                <div id="announcer-live-status" style="display: none; margin-top: 0.5rem; margin-bottom: 0.85rem; padding: 0.85rem 1rem; border-radius: 8px; background: rgba(245, 158, 11, 0.12); border: 1px solid rgba(245, 158, 11, 0.35);">
                    <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.35rem;">
                        <span style="font-weight: 600; display: flex; align-items: center; gap: 0.5rem; font-size: 0.95rem;">
                            <span id="announcer-status-icon" style="font-size: 1.1rem;">⚠️</span>
                            <span id="announcer-status-title" style="color: #f59e0b;">Action Required: Turnstile Verification</span>
                        </span>
                        <span id="announcer-status-timer" style="font-size: 0.8rem; font-family: monospace; font-weight: 600; background: rgba(0,0,0,0.3); padding: 0.2rem 0.5rem; border-radius: 4px; color: #fde68a;">--:--</span>
                    </div>
                    <div id="announcer-status-message" style="font-size: 0.85rem; color: #e2e8f0; line-height: 1.4;">
                        Waiting for human verification...
                    </div>
                </div>
                <div style="display: flex; gap: 0.5rem; width: 100%;">
                    <button id="btn-announcer" class="btn" style="flex: 1;" onclick="triggerTask('announcer')">Start Table Setup</button>
                    <button id="btn-kill-announcer" class="btn" style="background: var(--danger); display: none; margin: 0; padding: 0 1rem; width: auto;" onclick="killTask('announcer')" title="Stop running task">Stop</button>
                </div>
            </div>

            <!-- Staged Games Queue Card -->
            <div class="card full-width" id="staged-queue-card">
                <h2>
                    <span style="display: flex; align-items: center; gap: 0.5rem;">
                        <span>📋 Staged Games Queue</span>
                    </span>
                    <span id="staged-queue-badge" class="status-badge status-idle">0 Days Staged</span>
                </h2>
                <p class="subtitle">Pre-create upcoming game tables in advance in one sitting. On game night, healthy staged tables are announced automatically with zero manual Turnstile intervention.</p>
                
                <!-- Batch Staging Controls -->
                <div style="display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; margin-top: 1rem; margin-bottom: 1rem; background: rgba(0,0,0,0.2); padding: 0.75rem 1rem; border-radius: 6px; border: 1px solid var(--border-color);">
                    <div style="display: flex; align-items: center; gap: 0.6rem;">
                        <label for="sel-stage-days" style="font-size: 0.85rem; font-weight: 600; color: #fff;">Stage Upcoming:</label>
                        <select id="sel-stage-days" style="background: rgba(0,0,0,0.35); color: #fff; border: 1px solid var(--border-color); padding: 0.35rem 0.6rem; border-radius: 4px; outline: none; cursor: pointer;">
                            <option value="1">Next 1 Scheduled Game Night</option>
                            <option value="2" selected>Next 2 Scheduled Game Nights</option>
                            <option value="3">Next 3 Scheduled Game Nights</option>
                            <option value="4">Next 4 Scheduled Game Nights (Safe Window)</option>
                        </select>
                    </div>
                    <div style="display: flex; gap: 0.5rem;">
                        <button id="btn-stage-batch" class="btn" style="background: #2563eb; width: auto; margin: 0; padding: 0.45rem 1rem; font-size: 0.85rem;" onclick="triggerStageBatch()">+ Stage Games Now</button>
                        <button id="btn-verify-staged" class="btn" style="background: rgba(255,255,255,0.08); border: 1px solid var(--border-color); width: auto; margin: 0; padding: 0.45rem 0.8rem; font-size: 0.85rem;" onclick="triggerVerifyStaged()" title="Ping all staged room URLs on Poker Now to verify active status">🔍 Verify Links</button>
                        <button id="btn-purge-all-staged" class="btn" style="background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.3); color: #fca5a5; width: auto; margin: 0; padding: 0.45rem 0.8rem; font-size: 0.85rem;" onclick="purgeAllStaged()" title="Purge all staged games">🗑️ Purge All</button>
                    </div>
                </div>

                <!-- Staged List Container -->
                <div id="staged-list-container">
                    <div id="staged-empty-message" style="color: var(--text-muted); font-size: 0.85rem; padding: 1.25rem; text-align: center; border: 1px dashed rgba(255,255,255,0.1); border-radius: 6px;">
                        No upcoming games currently staged. Use the controls above to pre-stage upcoming sessions in a single sitting.
                    </div>
                    <div id="staged-items-list" style="display: flex; flex-direction: column; gap: 0.75rem;"></div>
                </div>
            </div>

            <!-- Settlement Card -->
            <div class="card">
                <h2>
                    <span>Payout Settlement</span>
                    <span id="settlement-badge" class="status-badge status-idle">Idle</span>
                </h2>
                <p class="subtitle">Manually downloads cashout logs for current tables, runs payouts optimization, and emails results.</p>
                <div style="margin-top: 1rem; margin-bottom: 0.75rem;">
                    <label for="settlement-desc" style="display: block; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.2rem; font-weight: 600;">Settlement Description/Date:</label>
                    <input type="text" id="settlement-desc" class="input-field" placeholder="e.g. 062726" style="width: 100%; box-sizing: border-box; background: rgba(0,0,0,0.2); color: #fff; border: 1px solid var(--border-color); padding: 0.5rem; border-radius: 4px;">
                </div>
                <!-- Checklist wrapper for last run games -->
                <div id="checklist-wrapper" style="margin-bottom: 0.75rem; display: none;">
                    <label style="display: block; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.4rem; font-weight: 600;">Select Tables from Last Run:</label>
                    <div id="settlement-checklist" style="background: rgba(0,0,0,0.15); border: 1px solid var(--border-color); border-radius: 4px; padding: 0.6rem; display: flex; flex-direction: column; gap: 0.5rem; max-height: 120px; overflow-y: auto;">
                        <!-- Populated dynamically -->
                    </div>
                </div>
                <div style="margin-bottom: 1rem;">
                    <label for="settlement-games" style="display: block; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.2rem; font-weight: 600;">Additional Game URLs or IDs (or edit list manually):</label>
                    <textarea id="settlement-games" class="input-field" placeholder="pgl_... or https://pokernow.club/games/pgl_..." style="width: 100%; box-sizing: border-box; min-height: 70px; resize: vertical; background: rgba(0,0,0,0.2); color: #fff; border: 1px solid var(--border-color); padding: 0.5rem; border-radius: 4px; font-family: monospace; font-size: 0.85rem;"></textarea>
                </div>
                <div style="display: flex; align-items: center; gap: 0.4rem; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 0.5rem;">
                    <input type="checkbox" id="chk-settlement-test" style="cursor: pointer;">
                    <label for="chk-settlement-test" style="cursor: pointer;" title="Runs calculations only and prints to logs. No emails/Discord.">Run in TEST mode (Calculations only, no notifications)</label>
                </div>
                <div style="display: flex; align-items: center; gap: 0.4rem; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 1rem;">
                    <input type="checkbox" id="chk-settlement-draft" style="cursor: pointer;">
                    <label for="chk-settlement-draft" style="cursor: pointer;" title="Creates an email draft in Gmail that you must manually approve here.">Draft email only (requires manual approval)</label>
                </div>
                <div style="display: flex; gap: 0.5rem; width: 100%;">
                    <button id="btn-settlement" class="btn" style="flex: 1;" onclick="triggerTask('settlement')">Run Manual Settlement</button>
                    <button id="btn-kill-settlement" class="btn" style="background: var(--danger); display: none; margin: 0; padding: 0 1rem; width: auto;" onclick="killTask('settlement')" title="Stop running task">Stop</button>
                </div>
            </div>

            <!-- Active Games Card -->
            <div class="card full-width">
                <h2>Active Game Tables <span id="active-date" style="font-size: 0.85rem; color: var(--text-muted);"></span></h2>
                <div id="active-games-container" class="games-list">
                    <!-- Loaded dynamically -->
                </div>
            </div>

            <!-- Schedule Editor Card -->
            <div class="card full-width">
                <h2 class="collapsible-header" id="schedule-header" onclick="toggleCollapsible('schedule-editor', 'schedule-header')">
                    <span>Main Schedule Editor</span>
                </h2>
                <div id="schedule-editor" class="collapsible-content">
                    <p class="subtitle" style="margin-bottom: 1.5rem;">Configure standard tables automatically scheduled for weekday runs.</p>
                    
                    <div style="background: rgba(239, 68, 68, 0.08); border-left: 4px solid #ef4444; padding: 0.8rem 1rem; border-radius: 4px; margin-bottom: 1.5rem; display: flex; align-items: center; justify-content: space-between;">
                        <div>
                            <div style="font-weight: 600; color: #f87171; margin-bottom: 0.2rem;">Kill Switch: Skip Scheduled Run Tonight</div>
                            <div style="font-size: 0.85rem; color: var(--text-muted);">Enable this to cancel the automatic 5:00 PM table creation just for today.</div>
                        </div>
                        <div>
                            <label class="switch" style="position: relative; display: inline-block; width: 44px; height: 24px;">
                                <input type="checkbox" id="chk-skip-schedule" onchange="toggleSkipSchedule()" style="opacity: 0; width: 0; height: 0;">
                                <span class="slider" style="position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: #3f3f46; transition: .4s; border-radius: 24px;"></span>
                                <style>
                                    #chk-skip-schedule:checked + .slider { background-color: #ef4444; }
                                    #chk-skip-schedule:checked + .slider:before { transform: translateX(20px); }
                                    .slider:before { position: absolute; content: ""; height: 18px; width: 18px; left: 3px; bottom: 3px; background-color: white; transition: .4s; border-radius: 50%; }
                                </style>
                            </label>
                        </div>
                    </div>

                    <div id="schedule-container" class="schedule-grid">
                        <!-- Loaded dynamically -->
                    </div>
                    <div class="btn-save-container">
                        <button class="btn-action btn-secondary" onclick="loadSchedule()">Reset Changes</button>
                        <button class="btn-action btn-primary" onclick="saveSchedule()">Save Schedule</button>
                    </div>
                </div>
            </div>



            <!-- Adhoc Game Launcher Card -->
            <div class="card full-width">
                <h2 class="collapsible-header" id="adhoc-header" onclick="toggleCollapsible('adhoc-launcher', 'adhoc-header')">
                    <span>Launch Ad-hoc Session</span>
                </h2>
                <div id="adhoc-launcher" class="collapsible-content">
                    <p class="subtitle" style="margin-bottom: 1rem;">Configure and start a one-time game session tonight with custom stakes.</p>
                    <div class="adhoc-builder">
                        <div id="adhoc-tables-container" class="adhoc-tables">
                            <!-- Rows added dynamically -->
                        </div>
                        <button class="btn-add-game" onclick="addAdhocRow()">+ Add Another Table</button>

                        <div style="display: flex; align-items: center; gap: 0.4rem; margin-top: 1rem; font-size: 0.85rem; color: var(--text-muted);">
                            <input type="checkbox" id="chk-adhoc-draft" style="cursor: pointer;">
                            <label for="chk-adhoc-draft" style="cursor: pointer;">Draft email only (requires manual approval)</label>
                        </div>

                        <div class="btn-save-container">
                            <button id="btn-launch-adhoc" class="btn-action btn-primary" style="padding: 0.7rem 1.5rem;" onclick="launchAdhoc()">Launch Ad-hoc Session</button>
                        </div>
                    </div>
                </div>
            </div>

            <!-- Admin Logs Section -->
            <div id="admin-activity-card" class="card full-width" style="position: relative;">
                <h2>Admin Activity Logs</h2>
                
                <!-- PIN Overlay -->
                <div id="activity-pin-overlay" style="display: none; padding: 2.5rem 1rem; text-align: center;">
                    <div style="font-size: 3rem; margin-bottom: 1rem;">🔒</div>
                    <h3 style="font-size: 1.25rem; font-weight: 600; margin-bottom: 0.5rem; color: var(--text-color);">Admin logs are locked</h3>
                    <p style="font-size: 0.85rem; color: var(--text-muted); margin-bottom: 1.5rem;">Please enter the 4-digit PIN to view activity logs and database links.</p>
                    <div style="display: flex; justify-content: center; gap: 0.5rem; align-items: center; max-width: 320px; margin: 0 auto;">
                        <input type="password" id="admin-pin-input" maxlength="4" placeholder="••••" style="background: rgba(15, 23, 42, 0.6); border: 1px solid var(--border-color); border-radius: 8px; color: #fff; padding: 0.6rem; font-size: 1.1rem; letter-spacing: 0.5em; text-align: center; width: 120px; font-family: monospace;" onkeyup="checkPinInput(event)">
                        <button class="btn-action btn-primary" onclick="unlockAdminLogs()" style="margin: 0; padding: 0.6rem 1.2rem;">Unlock</button>
                    </div>
                    <div id="pin-error-msg" style="color: var(--danger); font-size: 0.8rem; margin-top: 0.75rem; display: none;">Invalid PIN!</div>
                </div>

                <div id="admin-activity-content" style="display: none;">
                    <div style="margin-bottom: 1.25rem; padding: 0.85rem 1.25rem; background: rgba(79, 70, 229, 0.12); border: 1px solid rgba(79, 70, 229, 0.3); border-radius: 8px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.75rem;">
                        <div style="display: flex; align-items: center; gap: 0.75rem;">
                            <span style="font-size: 1.5rem;">📊</span>
                            <div>
                                <div style="font-weight: 600; color: #a5b4fc; font-size: 0.95rem;">Stats Database & Player Analytics</div>
                                <div style="font-size: 0.8rem; color: var(--text-muted);">View overall win/loss trajectory, player leaderboards, and session history.</div>
                            </div>
                        </div>
                        <a href="/analytics" style="padding: 0.45rem 1rem; background: var(--primary); color: white; text-decoration: none; border-radius: 6px; font-size: 0.85rem; font-weight: 600; display: inline-flex; align-items: center; gap: 0.4rem; transition: all 0.2s; white-space: nowrap;">Open Stats Database →</a>
                    </div>

                    <div style="max-height: 250px; overflow-y: auto; border: 1px solid rgba(255,255,255,0.08); border-radius: 8px; background: rgba(15, 23, 42, 0.4); padding: 10px;">
                        <table style="width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; font-family:'Outfit',sans-serif;">
                            <thead>
                                <tr style="border-bottom: 1px solid rgba(255,255,255,0.1); color: #94a3b8; font-weight: 600;">
                                    <th style="padding: 8px;">Time</th>
                                    <th style="padding: 8px;">Admin</th>
                                    <th style="padding: 8px;">Action</th>
                                    <th style="padding: 8px;">Details</th>
                                    <th style="padding: 8px;">IP</th>
                                </tr>
                            </thead>
                            <tbody id="admin-activity-table-body">
                                <tr><td colspan="5" style="padding: 15px; text-align: center; color: #94a3b8;">Loading activity logs...</td></tr>
                            </tbody>
                        </table>
                    </div>
                    
                    <div style="margin-top: 1rem; font-size: 0.85rem; color: var(--text-muted); display: flex; align-items: center; gap: 0.4rem;">
                        <input type="checkbox" id="chk-system-logs-pin" style="cursor: pointer;" onchange="toggleSystemLogsPin(this)">
                        <label for="chk-system-logs-pin" style="cursor: pointer;">Hide System Logs & Outputs behind PIN</label>
                    </div>
                </div>
            </div>

            <!-- Logs Section -->
            <div id="admin-logs-card" class="card full-width" style="position: relative;">
                <h2>System Logs & Outputs</h2>
                
                <div id="admin-logs-content">
                    <div id="announcer-stdout-container" class="console-container">
                        <div class="console-header">
                            <span>Announcer Logs (Stdout)</span>
                            <span id="announcer-stdout-time" class="log-meta"></span>
                            <button class="copy-btn" onclick="copyConsole('announcer-stdout', this)">Copy</button>
                        </div>
                        <pre id="announcer-stdout">Loading logs...</pre>
                    </div>
                    
                    <div id="announcer-stderr-container" class="console-container error-log">
                        <div class="console-header">
                            <span>Announcer Errors (Stderr) <span id="announcer-stderr-badge" class="badge"></span></span>
                            <span id="announcer-stderr-time" class="log-meta"></span>
                            <button class="copy-btn" onclick="copyConsole('announcer-stderr', this)">Copy</button>
                        </div>
                        <pre id="announcer-stderr">Loading logs...</pre>
                    </div>
                    
                    <hr style="margin: 2rem 0; border: none; border-top: 1px solid var(--border-color);">
                    
                    <div id="settlement-stdout-container" class="console-container">
                        <div class="console-header">
                            <span>Settlement Logs (Stdout)</span>
                            <span id="settlement-stdout-time" class="log-meta"></span>
                            <button class="copy-btn" onclick="copyConsole('settlement-stdout', this)">Copy</button>
                        </div>
                        <pre id="settlement-stdout">Loading logs...</pre>
                    </div>
                    
                    <div id="settlement-stderr-container" class="console-container error-log">
                        <div class="console-header">
                            <span>Settlement Errors (Stderr) <span id="settlement-stderr-badge" class="badge"></span></span>
                            <span id="settlement-stderr-time" class="log-meta"></span>
                            <button class="copy-btn" onclick="copyConsole('settlement-stderr', this)">Copy</button>
                        </div>
                        <pre id="settlement-stderr">Loading logs...</pre>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
        function updateDashboard() {
            fetch('/api/status')
                .then(res => {
                    if (!res.ok) {
                        return res.json().catch(() => ({
                            error: `Server returned HTTP ${res.status}`,
                            server_time: 'Offline (HTTP ' + res.status + ')'
                        }));
                    }
                    return res.json();
                })
                .then(data => {
                    // Update server timestamp immediately at the start
                    const tsElem = document.getElementById('server-timestamp');
                    if (tsElem && data) {
                        if (data.error && !data.server_time) {
                            tsElem.textContent = 'Offline (' + (data.error.length > 35 ? data.error.substring(0, 32) + '...' : data.error) + ')';
                            tsElem.style.color = '#ef4444';
                        } else {
                            tsElem.textContent = data.server_time || 'Offline';
                            tsElem.style.color = (data.error || !data.server_time) ? '#f59e0b' : '#10b981';
                        }
                    }

                    if (!data || data.error) {
                        console.warn("Status endpoint error or offline agent:", data ? data.error : "No data received");
                        return;
                    }

                    // Update Diagnosis Card
                    const diagCard = document.getElementById('diagnostic-card');
                    const hasHistory = data.errors_history && data.errors_history.length > 0;
                    
                    if ((data.diagnosis && data.diagnosis.status !== 'info') || hasHistory) {
                        diagCard.style.display = 'block';
                        
                        const diagActiveContainer = document.getElementById('diag-active-container');
                        const diagActiveStatus = document.getElementById('diag-active-status');
                        const diagActiveMeta = document.getElementById('diag-active-meta');
                        const diagExplanation = document.getElementById('diag-explanation');
                        const diagStepsContainer = document.getElementById('diag-steps-container');
                        const diagSteps = document.getElementById('diag-steps');
                        const btnAckActive = document.getElementById('btn-acknowledge-active');
                        const actActionContainer = document.getElementById('diag-active-action-container');
                        
                        const diagTitle = document.getElementById('diag-title');
                        if (data.diagnosis && data.diagnosis.status !== 'info' && data.diagnosis.timestamp) {
                            diagTitle.innerHTML = `<span>Diagnostic Advisor <span style="font-size: 0.85rem; color: var(--text-muted); font-weight: normal; margin-left: 0.5rem;">(${data.diagnosis.timestamp})</span></span>`;
                        } else {
                            diagTitle.innerHTML = `<span>Diagnostic Advisor</span>`;
                        }

                        // Active diagnosis update
                        if (data.diagnosis && data.diagnosis.status !== 'info') {
                            diagActiveContainer.style.display = 'block';
                            diagExplanation.textContent = data.diagnosis.explanation;
                            
                            if (data.diagnosis.status === 'error') {
                                if (data.diagnosis.acknowledged) {
                                    diagActiveStatus.innerHTML = `⚠️ Active Issue Acknowledged: <span style="color: var(--success); font-weight: 800;">${data.diagnosis.title}</span>`;
                                    diagActiveMeta.textContent = `Timestamp: ${data.diagnosis.timestamp || 'N/A'}`;
                                    diagCard.style.borderColor = 'rgba(16, 185, 129, 0.25)';
                                    diagCard.style.boxShadow = '0 0 15px rgba(16, 185, 129, 0.05)';
                                    diagActiveContainer.style.background = 'rgba(16, 185, 129, 0.03)';
                                    diagActiveContainer.style.borderColor = 'rgba(16, 185, 129, 0.1)';
                                    actActionContainer.style.display = 'none';
                                } else {
                                    diagActiveStatus.innerHTML = `⚠️ Active Issue: <span style="color: var(--danger); font-weight: 800;">${data.diagnosis.title}</span>`;
                                    diagActiveMeta.textContent = `Timestamp: ${data.diagnosis.timestamp || 'N/A'}`;
                                    diagCard.style.borderColor = 'rgba(239, 68, 68, 0.4)';
                                    diagCard.style.boxShadow = '0 0 25px rgba(239, 68, 68, 0.15)';
                                    diagActiveContainer.style.background = 'rgba(239, 68, 68, 0.03)';
                                    diagActiveContainer.style.borderColor = 'rgba(239, 68, 68, 0.1)';
                                    actActionContainer.style.display = 'flex';
                                    btnAckActive.textContent = 'Acknowledge Issue';
                                    btnAckActive.onclick = () => acknowledgeError(data.diagnosis.id);
                                }
                                diagStepsContainer.style.display = 'block';
                            } else if (data.diagnosis.status === 'success') {
                                diagActiveStatus.innerHTML = `✅ System Status: <span style="color: var(--success); font-weight: 800;">${data.diagnosis.title}</span>`;
                                diagActiveMeta.textContent = data.diagnosis.timestamp ? `Last Run: ${data.diagnosis.timestamp}` : '';
                                diagCard.style.borderColor = 'rgba(16, 185, 129, 0.4)';
                                diagCard.style.boxShadow = '0 0 25px rgba(16, 185, 129, 0.15)';
                                diagActiveContainer.style.background = 'rgba(16, 185, 129, 0.03)';
                                diagActiveContainer.style.borderColor = 'rgba(16, 185, 129, 0.1)';
                                diagStepsContainer.style.display = 'none';
                                actActionContainer.style.display = 'none';
                            }
                            
                            // Populate steps
                            diagSteps.innerHTML = '';
                            if (data.diagnosis.steps) {
                                data.diagnosis.steps.forEach(step => {
                                    const li = document.createElement('li');
                                    li.innerHTML = step;
                                    diagSteps.appendChild(li);
                                });
                            }
                        } else {
                            diagActiveContainer.style.display = 'none';
                            diagCard.style.borderColor = 'var(--border-color)';
                            diagCard.style.boxShadow = 'none';
                        }
                        
                        // History list update
                        const historyContainer = document.getElementById('diag-history-container');
                        const historyList = document.getElementById('diag-history-list');
                        historyList.innerHTML = '';
                        if (hasHistory) {
                            historyContainer.style.display = 'block';
                            data.errors_history.forEach(err => {
                                const div = document.createElement('div');
                                div.className = 'history-item';
                                div.style.background = 'rgba(255,255,255,0.015)';
                                div.style.border = '1px solid rgba(255,255,255,0.04)';
                                div.style.padding = '0.75rem';
                                div.style.borderRadius = '8px';
                                div.style.display = 'flex';
                                div.style.flexDirection = 'column';
                                div.style.gap = '0.35rem';
                                
                                const headerDiv = document.createElement('div');
                                headerDiv.style.display = 'flex';
                                headerDiv.style.justifyContent = 'space-between';
                                headerDiv.style.alignItems = 'center';
                                headerDiv.style.width = '100%';
                                
                                const metaSpan = document.createElement('span');
                                metaSpan.style.fontSize = '0.78rem';
                                metaSpan.style.color = 'var(--text-muted)';
                                metaSpan.style.fontWeight = '600';
                                metaSpan.textContent = `📅 ${err.timestamp} • ${err.source.toUpperCase()}`;
                                headerDiv.appendChild(metaSpan);
                                
                                if (err.acknowledged) {
                                    const ackSpan = document.createElement('span');
                                    ackSpan.style.fontSize = '0.75rem';
                                    ackSpan.style.color = 'var(--success)';
                                    ackSpan.style.fontWeight = '700';
                                    ackSpan.textContent = '✓ Acknowledged';
                                    headerDiv.appendChild(ackSpan);
                                } else {
                                    const ackBtn = document.createElement('button');
                                    ackBtn.className = 'btn-action';
                                    ackBtn.style.fontSize = '0.72rem';
                                    ackBtn.style.padding = '0.2rem 0.5rem';
                                    ackBtn.style.margin = '0';
                                    ackBtn.style.background = 'var(--primary)';
                                    ackBtn.style.cursor = 'pointer';
                                    ackBtn.textContent = 'Acknowledge';
                                    ackBtn.onclick = (e) => {
                                        e.stopPropagation();
                                        acknowledgeError(err.id);
                                    };
                                    headerDiv.appendChild(ackBtn);
                                }
                                div.appendChild(headerDiv);
                                
                                const titleDiv = document.createElement('div');
                                titleDiv.style.fontSize = '0.88rem';
                                titleDiv.style.fontWeight = '700';
                                titleDiv.style.color = err.acknowledged ? 'var(--text-muted)' : '#fff';
                                titleDiv.style.cursor = 'pointer';
                                titleDiv.title = 'Click to show/hide details';
                                titleDiv.textContent = `⚠️ ${err.title}`;
                                div.appendChild(titleDiv);
                                
                                const expDiv = document.createElement('div');
                                expDiv.style.fontSize = '0.82rem';
                                expDiv.style.color = 'var(--text-muted)';
                                expDiv.textContent = err.explanation;
                                div.appendChild(expDiv);
                                
                                const stepsSubContainer = document.createElement('div');
                                stepsSubContainer.style.display = 'none';
                                stepsSubContainer.style.marginTop = '0.5rem';
                                stepsSubContainer.style.background = 'rgba(0,0,0,0.2)';
                                stepsSubContainer.style.padding = '0.5rem';
                                stepsSubContainer.style.borderRadius = '6px';
                                stepsSubContainer.style.border = '1px solid rgba(255,255,255,0.03)';
                                
                                const stepsTitle = document.createElement('div');
                                stepsTitle.style.fontSize = '0.72rem';
                                stepsTitle.style.fontWeight = '600';
                                stepsTitle.style.color = 'var(--text-muted)';
                                stepsTitle.style.marginBottom = '0.25rem';
                                stepsTitle.textContent = 'STEPS TO RESOLVE:';
                                stepsSubContainer.appendChild(stepsTitle);
                                
                                const ul = document.createElement('ul');
                                ul.style.listStyleType = 'none';
                                ul.style.paddingLeft = '0';
                                err.steps.forEach(step => {
                                    const li = document.createElement('li');
                                    li.style.fontSize = '0.78rem';
                                    li.style.color = 'var(--text-muted)';
                                    li.innerHTML = `• ${step}`;
                                    ul.appendChild(li);
                                });
                                stepsSubContainer.appendChild(ul);
                                div.appendChild(stepsSubContainer);
                                
                                titleDiv.onclick = () => {
                                    stepsSubContainer.style.display = stepsSubContainer.style.display === 'none' ? 'block' : 'none';
                                };
                                
                                historyList.appendChild(div);
                            });
                        } else {
                            historyContainer.style.display = 'none';
                        }
                    } else {
                        diagCard.style.display = 'none';
                    }

                    // Update Announcer Status
                    const announcerBadge = document.getElementById('announcer-badge');
                    const btnAnnouncer = document.getElementById('btn-announcer');
                    const btnKillAnnouncer = document.getElementById('btn-kill-announcer');
                    const liveStatusBox = document.getElementById('announcer-live-status');
                    const liveStatusIcon = document.getElementById('announcer-status-icon');
                    const liveStatusTitle = document.getElementById('announcer-status-title');
                    const liveStatusMsg = document.getElementById('announcer-status-message');
                    const liveStatusTimer = document.getElementById('announcer-status-timer');
                    const setupStatus = data.setup_status || {};

                    if (data.announcer_running) {
                        btnKillAnnouncer.style.display = 'block';
                        btnAnnouncer.disabled = true;

                        if (setupStatus.active && setupStatus.status === 'waiting_turnstile') {
                            announcerBadge.textContent = 'Turnstile Required (' + (setupStatus.current_table || 1) + '/' + (setupStatus.total_tables || 3) + ')';
                            announcerBadge.className = 'status-badge status-warning';
                            btnAnnouncer.textContent = 'Waiting for Turnstile Click...';

                            if (liveStatusBox) {
                                liveStatusBox.style.display = 'block';
                                liveStatusBox.style.background = 'rgba(245, 158, 11, 0.15)';
                                liveStatusBox.style.borderColor = 'rgba(245, 158, 11, 0.45)';
                                if (liveStatusIcon) liveStatusIcon.textContent = '⚠️';
                                if (liveStatusTitle) {
                                    liveStatusTitle.style.color = '#f59e0b';
                                    liveStatusTitle.textContent = 'Action Required: Verify Table ' + (setupStatus.current_table || 1) + ' of ' + (setupStatus.total_tables || 3) + (setupStatus.game_type ? ' (' + setupStatus.game_type + ')' : '');
                                }
                                if (liveStatusMsg) {
                                    liveStatusMsg.textContent = 'Switch to Chrome on your Mac Mini (or open Remote Desktop) and click "Verify you are human". Setup will continue automatically once verified.';
                                }
                                if (liveStatusTimer) {
                                    const rem = setupStatus.seconds_remaining || 0;
                                    const mins = Math.floor(rem / 60);
                                    const secs = rem % 60;
                                    liveStatusTimer.textContent = 'Timeout in ' + mins + ':' + (secs < 10 ? '0' : '') + secs;
                                }
                            }
                        } else if (setupStatus.active && setupStatus.status === 'configuring') {
                            announcerBadge.textContent = 'Configuring Table ' + (setupStatus.current_table || 1);
                            announcerBadge.className = 'status-badge status-running';
                            btnAnnouncer.textContent = 'Configuring Table ' + (setupStatus.current_table || 1) + '...';

                            if (liveStatusBox) {
                                liveStatusBox.style.display = 'block';
                                liveStatusBox.style.background = 'rgba(59, 130, 246, 0.15)';
                                liveStatusBox.style.borderColor = 'rgba(59, 130, 246, 0.45)';
                                if (liveStatusIcon) liveStatusIcon.textContent = '⚙️';
                                if (liveStatusTitle) {
                                    liveStatusTitle.style.color = '#60a5fa';
                                    liveStatusTitle.textContent = 'Configuring Table ' + (setupStatus.current_table || 1) + ' of ' + (setupStatus.total_tables || 3);
                                }
                                if (liveStatusMsg) {
                                    liveStatusMsg.textContent = setupStatus.message || 'Applying game stakes and table configurations...';
                                }
                                if (liveStatusTimer) liveStatusTimer.textContent = 'In Progress';
                            }
                        } else if (setupStatus.active && setupStatus.status === 'table_complete') {
                            announcerBadge.textContent = 'Table ' + (setupStatus.current_table || 1) + ' Ready';
                            announcerBadge.className = 'status-badge status-running';
                            btnAnnouncer.textContent = 'Next Table...';

                            if (liveStatusBox) {
                                liveStatusBox.style.display = 'block';
                                liveStatusBox.style.background = 'rgba(16, 185, 129, 0.15)';
                                liveStatusBox.style.borderColor = 'rgba(16, 185, 129, 0.45)';
                                if (liveStatusIcon) liveStatusIcon.textContent = '✅';
                                if (liveStatusTitle) {
                                    liveStatusTitle.style.color = '#10b981';
                                    liveStatusTitle.textContent = 'Table ' + (setupStatus.current_table || 1) + ' Ready!';
                                }
                                if (liveStatusMsg) {
                                    liveStatusMsg.textContent = setupStatus.message || 'Table created and configured.';
                                }
                                if (liveStatusTimer) liveStatusTimer.textContent = 'Advancing...';
                            }
                        } else {
                            announcerBadge.textContent = 'Running';
                            announcerBadge.className = 'status-badge status-running';
                            btnAnnouncer.textContent = 'Setting up Tables...';

                            if (liveStatusBox) {
                                liveStatusBox.style.display = 'block';
                                liveStatusBox.style.background = 'rgba(148, 163, 184, 0.1)';
                                liveStatusBox.style.borderColor = 'rgba(148, 163, 184, 0.25)';
                                if (liveStatusIcon) liveStatusIcon.textContent = '⏳';
                                if (liveStatusTitle) {
                                    liveStatusTitle.style.color = '#e2e8f0';
                                    liveStatusTitle.textContent = 'Table Setup Initializing';
                                }
                                if (liveStatusMsg) {
                                    liveStatusMsg.textContent = setupStatus.message || 'Starting Chrome and loading Poker Now lobby...';
                                }
                                if (liveStatusTimer) liveStatusTimer.textContent = '';
                            }
                        }
                    } else {
                        announcerBadge.textContent = 'Idle';
                        announcerBadge.className = 'status-badge status-idle';
                        btnAnnouncer.disabled = data.settlement_running;
                        btnAnnouncer.textContent = 'Start Table Setup';
                        btnKillAnnouncer.style.display = 'none';

                        if (liveStatusBox) {
                            liveStatusBox.style.display = 'none';
                        }
                    }

                    // Update Settlement Status
                    const settlementBadge = document.getElementById('settlement-badge');
                    const btnSettlement = document.getElementById('btn-settlement');
                    const btnKillSettlement = document.getElementById('btn-kill-settlement');
                    if (data.settlement_running) {
                        settlementBadge.textContent = 'Running';
                        settlementBadge.className = 'status-badge status-running';
                        btnSettlement.disabled = true;
                        btnSettlement.textContent = 'Calculating Payouts...';
                        btnKillSettlement.style.display = 'block';
                    } else {
                        settlementBadge.textContent = 'Idle';
                        settlementBadge.className = 'status-badge status-idle';
                        btnSettlement.disabled = data.announcer_running;
                        btnSettlement.textContent = 'Run Manual Settlement';
                        btnKillSettlement.style.display = 'none';
                    }

                    // Update Logs
                    document.getElementById('announcer-stdout').textContent = data.announcer_stdout;
                    document.getElementById('announcer-stderr').textContent = data.announcer_stderr;
                    document.getElementById('settlement-stdout').textContent = data.settlement_stdout;
                    document.getElementById('settlement-stderr').textContent = data.settlement_stderr;

                    // Announcer Logs Metadata & Badges
                    const aStdoutTime = document.getElementById('announcer-stdout-time');
                    const aStderrTime = document.getElementById('announcer-stderr-time');
                    const aStderrBadge = document.getElementById('announcer-stderr-badge');
                    const aStderrContainer = document.getElementById('announcer-stderr-container');

                    if (data.announcer_start_time) {
                        aStdoutTime.textContent = 'Last Run: ' + data.announcer_start_time;
                    } else {
                        aStdoutTime.textContent = '';
                    }

                    if (data.announcer_error_time) {
                        aStderrTime.textContent = 'Error At: ' + data.announcer_error_time;
                    } else {
                        aStderrTime.textContent = '';
                    }

                    if (data.announcer_error_time) {
                        if (data.announcer_error_is_current) {
                            aStderrBadge.textContent = 'Active Error';
                            aStderrBadge.className = 'badge badge-active';
                            aStderrContainer.classList.remove('stale-log-box');
                        } else {
                            aStderrBadge.textContent = 'Stale / Resolved';
                            aStderrBadge.className = 'badge badge-stale';
                            aStderrContainer.classList.add('stale-log-box');
                        }
                    } else {
                        if (data.announcer_start_time) {
                            aStderrBadge.textContent = 'Success';
                            aStderrBadge.className = 'badge badge-success';
                        } else {
                            aStderrBadge.textContent = '';
                            aStderrBadge.className = 'badge';
                        }
                        aStderrContainer.classList.remove('stale-log-box');
                    }

                    // Settlement Logs Metadata & Badges
                    const sStdoutTime = document.getElementById('settlement-stdout-time');
                    const sStderrTime = document.getElementById('settlement-stderr-time');
                    const sStderrBadge = document.getElementById('settlement-stderr-badge');
                    const sStderrContainer = document.getElementById('settlement-stderr-container');

                    if (data.settlement_start_time) {
                        sStdoutTime.textContent = 'Last Run: ' + data.settlement_start_time;
                    } else {
                        sStdoutTime.textContent = '';
                    }

                    if (data.settlement_error_time) {
                        sStderrTime.textContent = 'Error At: ' + data.settlement_error_time;
                    } else {
                        sStderrTime.textContent = '';
                    }

                    if (data.settlement_error_time) {
                        if (data.settlement_error_is_current) {
                            sStderrBadge.textContent = 'Active Error';
                            sStderrBadge.className = 'badge badge-active';
                            sStderrContainer.classList.remove('stale-log-box');
                        } else {
                            sStderrBadge.textContent = 'Stale / Resolved';
                            sStderrBadge.className = 'badge badge-stale';
                            sStderrContainer.classList.add('stale-log-box');
                        }
                    } else {
                        if (data.settlement_start_time) {
                            sStderrBadge.textContent = 'Success';
                            sStderrBadge.className = 'badge badge-success';
                        } else {
                            sStderrBadge.textContent = '';
                            sStderrBadge.className = 'badge';
                        }
                        sStderrContainer.classList.remove('stale-log-box');
                    }

                    // Update Active Games
                    const activeContainer = document.getElementById('active-games-container');
                    const activeDate = document.getElementById('active-date');
                    activeContainer.innerHTML = '';
                    
                    // Hook up manual typing sync once
                    const textarea = document.getElementById('settlement-games');
                    if (!window.hasSetupTextareaSync) {
                        window.hasSetupTextareaSync = true;
                        textarea.addEventListener('input', () => {
                            updateCheckboxesFromTextarea();
                        });
                    }

                    function updateTextareaFromCheckboxes() {
                        const checkboxesList = document.getElementById('settlement-checklist');
                        if (!checkboxesList) return;
                        const checkedIds = [];
                        checkboxesList.querySelectorAll('input[type="checkbox"]:checked').forEach(c => {
                            checkedIds.push(c.value);
                        });
                        
                        // Keep any custom/other IDs that the user might have manually typed in that are not in the checklist
                        const existingIds = [];
                        const rawInput = textarea.value.trim();
                        if (rawInput) {
                            const tokens = rawInput.split(/[\s,\n]+/);
                            tokens.forEach(tok => {
                                let clean = tok.trim();
                                if (clean.includes("/games/")) {
                                    const parts = clean.split("/games/");
                                    if (parts.length > 1) {
                                        clean = parts[1].split(/[?#]/)[0];
                                    }
                                }
                                clean = clean.replace(/[^a-zA-Z0-9_-]/g, "");
                                if (clean && clean.startsWith("pgl") && clean.length >= 15) {
                                    existingIds.push(clean);
                                }
                            });
                        }
                        
                        const allKnownChecklistIds = (data.last_games && data.last_games.tables) ? data.last_games.tables.map(t => t.game_id) : [];
                        const customIds = existingIds.filter(id => !allKnownChecklistIds.includes(id));
                        
                        const finalIds = [...checkedIds, ...customIds];
                        textarea.value = finalIds.join('\n');
                    }

                    function updateCheckboxesFromTextarea() {
                        const checkboxesList = document.getElementById('settlement-checklist');
                        if (!checkboxesList) return;
                        const rawInput = textarea.value.trim();
                        const parsedIds = [];
                        if (rawInput) {
                            const tokens = rawInput.split(/[\s,\n]+/);
                            tokens.forEach(tok => {
                                let clean = tok.trim();
                                if (clean.includes("/games/")) {
                                    const parts = clean.split("/games/");
                                    if (parts.length > 1) {
                                        clean = parts[1].split(/[?#]/)[0];
                                    }
                                }
                                clean = clean.replace(/[^a-zA-Z0-9_-]/g, "");
                                if (clean && clean.startsWith("pgl") && clean.length >= 15) {
                                    parsedIds.push(clean);
                                }
                            });
                        }
                        checkboxesList.querySelectorAll('input[type="checkbox"]').forEach(chk => {
                            chk.checked = parsedIds.includes(chk.value);
                        });
                    }
                    
                    if (data.last_games && data.last_games.tables && data.last_games.tables.length > 0) {
                        activeDate.textContent = `(Game Date: ${data.last_games.date})`;
                        
                        // Auto-populate description if empty
                        const descInput = document.getElementById('settlement-desc');
                        if (!descInput.value.trim() && data.last_games.description) {
                            descInput.value = data.last_games.description;
                        }

                        // Populate dynamic checklist for payout settlement
                        const checklistWrapper = document.getElementById('checklist-wrapper');
                        const checkboxesList = document.getElementById('settlement-checklist');
                        if (checklistWrapper && checkboxesList) {
                            checklistWrapper.style.display = 'block';
                            
                            const runKey = data.last_games.date + "_" + data.last_games.game_ids.join("-");
                            if (window.lastChecklistRunKey !== runKey) {
                                window.lastChecklistRunKey = runKey;
                                checkboxesList.innerHTML = '';
                                
                                data.last_games.tables.forEach(t => {
                                    const container = document.createElement('label');
                                    container.style.display = 'flex';
                                    container.style.alignItems = 'center';
                                    container.style.gap = '8px';
                                    container.style.fontSize = '0.85rem';
                                    container.style.cursor = 'pointer';
                                    container.style.color = '#e2e8f0';
                                    container.style.userSelect = 'none';
                                    
                                    const chk = document.createElement('input');
                                    chk.type = 'checkbox';
                                    chk.value = t.game_id;
                                    chk.checked = true;
                                    chk.style.cursor = 'pointer';
                                    
                                    chk.addEventListener('change', () => {
                                        updateTextareaFromCheckboxes();
                                    });
                                    
                                    const stakes = (t.sb && t.bb) ? ` (${t.sb}/${t.bb})` : '';
                                    const labelText = document.createTextNode(`${t.game_type.toUpperCase()}${stakes} - Table ${t.table_num} [${t.game_id}]`);
                                    
                                    container.appendChild(chk);
                                    container.appendChild(labelText);
                                    checkboxesList.appendChild(container);
                                });
                                
                                // Set initial textarea content
                                updateTextareaFromCheckboxes();
                            }
                        }

                        data.last_games.tables.forEach(t => {
                            const item = document.createElement('div');
                            item.className = 'game-item';
                            
                            const title = document.createElement('span');
                            title.className = 'game-title';
                            const stakes = (t.sb && t.bb) ? ` (${t.sb}/${t.bb})` : '';
                            title.textContent = `${t.game_type.toUpperCase()}${stakes} - Table ${t.table_num}`;
                            
                            const link = document.createElement('a');
                            link.className = 'game-link';
                            link.href = `https://www.pokernow.club/games/${t.game_id}`;
                            link.target = '_blank';
                            link.textContent = 'Open Room';
                            
                            item.appendChild(title);
                            item.appendChild(link);
                            activeContainer.appendChild(item);
                        });
                    } else {
                        activeDate.textContent = '';
                        activeContainer.innerHTML = '<div class="no-games">No active tables found. Click "Start Table Setup" to create them.</div>';
                    }
                    
                    // Update skip schedule banner and toggle
                    const skipBanner = document.getElementById('skip-schedule-banner');
                    if (data.skip_schedule_tonight) {
                        skipBanner.style.display = 'flex';
                    } else {
                        skipBanner.style.display = 'none';
                    }
                    
                    const chkSkip = document.getElementById('chk-skip-schedule');
                    if (chkSkip) {
                        // Only update visually if we aren't actively toggling it
                        if (document.activeElement !== chkSkip) {
                            chkSkip.checked = data.skip_schedule_tonight;
                        }
                    }

                    // Update draft banner
                    const draftBanner = document.getElementById('draft-banner');
                    if (data.pending_email && data.pending_email.has_draft) {
                        draftBanner.style.display = 'flex';
                        document.getElementById('draft-subject').textContent = data.pending_email.subject;
                    } else {
                        draftBanner.style.display = 'none';
                    }

                    // Update Staged Games Queue
                    updateStagedQueue();
                })
                .catch(err => {
                    console.error("Error updating dashboard:", err);
                    const tsElem = document.getElementById('server-timestamp');
                    if (tsElem) {
                        tsElem.textContent = 'Offline (Connection Error)';
                        tsElem.style.color = '#ef4444';
                    }
                });
        }

        function updateStagedQueue() {
            fetch('/api/staged-queue')
                .then(res => res.json())
                .then(data => {
                    if (!data || !data.success) return;
                    const items = data.staged || [];
                    const badge = document.getElementById('staged-queue-badge');
                    const emptyMsg = document.getElementById('staged-empty-message');
                    const listContainer = document.getElementById('staged-items-list');
                    if (!listContainer) return;

                    if (badge) {
                        badge.textContent = `${items.length} Day${items.length === 1 ? '' : 's'} Staged`;
                        badge.className = items.length > 0 ? 'status-badge status-running' : 'status-badge status-idle';
                    }

                    if (items.length === 0) {
                        if (emptyMsg) emptyMsg.style.display = 'block';
                        listContainer.innerHTML = '';
                        return;
                    }

                    if (emptyMsg) emptyMsg.style.display = 'none';
                    listContainer.innerHTML = '';

                    items.forEach(day => {
                        const row = document.createElement('div');
                        row.style.background = 'rgba(0,0,0,0.25)';
                        row.style.border = '1px solid var(--border-color)';
                        row.style.borderRadius = '8px';
                        row.style.padding = '0.85rem 1rem';
                        row.style.display = 'flex';
                        row.style.flexDirection = 'column';
                        row.style.gap = '0.5rem';

                        // Header with date, day name, health badge
                        const header = document.createElement('div');
                        header.style.display = 'flex';
                        header.style.alignItems = 'center';
                        header.style.justifyContent = 'space-between';
                        header.style.flexWrap = 'wrap';
                        header.style.gap = '0.5rem';

                        const titleWrap = document.createElement('div');
                        titleWrap.style.display = 'flex';
                        titleWrap.style.alignItems = 'center';
                        titleWrap.style.gap = '0.6rem';

                        const dateTitle = document.createElement('strong');
                        dateTitle.style.fontSize = '0.95rem';
                        dateTitle.style.color = '#fff';
                        dateTitle.textContent = `${day.day.toUpperCase()} • ${day.date} (${day.table_count} Table${day.table_count === 1 ? '' : 's'})`;
                        titleWrap.appendChild(dateTitle);

                        // Health Badge
                        const hBadge = document.createElement('span');
                        hBadge.style.fontSize = '0.72rem';
                        hBadge.style.padding = '0.2rem 0.5rem';
                        hBadge.style.borderRadius = '12px';
                        hBadge.style.fontWeight = '600';

                        if (day.health_badge === 'fresh') {
                            hBadge.style.background = 'rgba(16, 185, 129, 0.15)';
                            hBadge.style.color = '#10b981';
                            hBadge.style.border = '1px solid rgba(16, 185, 129, 0.3)';
                            hBadge.textContent = `🟢 Fresh (${day.age_days}d old)`;
                        } else if (day.health_badge === 'aging') {
                            hBadge.style.background = 'rgba(245, 158, 11, 0.15)';
                            hBadge.style.color = '#f59e0b';
                            hBadge.style.border = '1px solid rgba(245, 158, 11, 0.3)';
                            hBadge.textContent = `🟡 Aging (${day.age_days}d old)`;
                        } else {
                            hBadge.style.background = 'rgba(239, 68, 68, 0.15)';
                            hBadge.style.color = '#ef4444';
                            hBadge.style.border = '1px solid rgba(239, 68, 68, 0.3)';
                            hBadge.textContent = `🔴 Expired (>5d limit)`;
                        }
                        titleWrap.appendChild(hBadge);

                        // Status badge (Staged vs Announced)
                        const sBadge = document.createElement('span');
                        sBadge.style.fontSize = '0.72rem';
                        sBadge.style.padding = '0.2rem 0.5rem';
                        sBadge.style.borderRadius = '12px';
                        sBadge.style.fontWeight = '600';
                        sBadge.style.background = day.status === 'announced' ? 'rgba(59, 130, 246, 0.2)' : 'rgba(148, 163, 184, 0.15)';
                        sBadge.style.color = day.status === 'announced' ? '#60a5fa' : 'var(--text-muted)';
                        sBadge.style.border = '1px solid rgba(255,255,255,0.1)';
                        sBadge.textContent = day.status.toUpperCase();
                        titleWrap.appendChild(sBadge);

                        // Verified badge w/ date verified on mouseover
                        const vBadge = document.createElement('span');
                        vBadge.style.fontSize = '0.72rem';
                        vBadge.style.padding = '0.2rem 0.5rem';
                        vBadge.style.borderRadius = '12px';
                        vBadge.style.fontWeight = '600';
                        vBadge.style.cursor = 'help';
                        if (day.is_verified) {
                            if (day.all_healthy) {
                                if (day.probe_blocked) {
                                    vBadge.style.background = 'rgba(56, 189, 248, 0.15)';
                                    vBadge.style.color = '#7dd3fc';
                                    vBadge.style.border = '1px solid rgba(56, 189, 248, 0.35)';
                                    vBadge.textContent = '🛡️ Age Verified';
                                    vBadge.title = `Last checked: ${day.verified_at} • Within 5-day safe window (HTTP probe blocked by Cloudflare 403)`;
                                } else {
                                    vBadge.style.background = 'rgba(16, 185, 129, 0.15)';
                                    vBadge.style.color = '#34d399';
                                    vBadge.style.border = '1px solid rgba(16, 185, 129, 0.3)';
                                    vBadge.textContent = '🛡️ Verified';
                                    vBadge.title = `Last verified: ${day.verified_at} • All tables active & responsive on Poker Now`;
                                }
                            } else {
                                vBadge.style.background = 'rgba(239, 68, 68, 0.15)';
                                vBadge.style.color = '#fca5a5';
                                vBadge.style.border = '1px solid rgba(239, 68, 68, 0.3)';
                                vBadge.textContent = '⚠️ Issue Detected';
                                vBadge.title = `Verified: ${day.verified_at} • One or more tables failed health check`;
                            }
                        } else {
                            vBadge.style.background = 'rgba(148, 163, 184, 0.1)';
                            vBadge.style.color = 'var(--text-muted)';
                            vBadge.style.border = '1px solid rgba(255, 255, 255, 0.08)';
                            vBadge.textContent = '🛡️ Unverified';
                            vBadge.title = 'This staged session has not yet been probed by the health checker';
                        }
                        titleWrap.appendChild(vBadge);

                        header.appendChild(titleWrap);

                        // Action buttons: Send Email Now, Regenerate & Purge
                        const btnGroup = document.createElement('div');
                        btnGroup.style.display = 'flex';
                        btnGroup.style.gap = '0.4rem';

                        const btnAnnounce = document.createElement('button');
                        btnAnnounce.className = 'btn';
                        btnAnnounce.style.width = 'auto';
                        btnAnnounce.style.margin = '0';
                        btnAnnounce.style.padding = '0.3rem 0.7rem';
                        btnAnnounce.style.fontSize = '0.75rem';
                        btnAnnounce.style.background = 'rgba(16, 185, 129, 0.2)';
                        btnAnnounce.style.border = '1px solid rgba(16, 185, 129, 0.5)';
                        btnAnnounce.style.color = '#6ee7b7';
                        btnAnnounce.textContent = '📧 Send Email Now';
                        btnAnnounce.title = 'Send announcement email & calendar invite to players right now';
                        btnAnnounce.onclick = () => announceStagedDay(day.date, day.day);

                        const btnRegen = document.createElement('button');
                        btnRegen.className = 'btn';
                        btnRegen.style.width = 'auto';
                        btnRegen.style.margin = '0';
                        btnRegen.style.padding = '0.3rem 0.7rem';
                        btnRegen.style.fontSize = '0.75rem';
                        btnRegen.style.background = 'rgba(59, 130, 246, 0.15)';
                        btnRegen.style.border = '1px solid rgba(59, 130, 246, 0.4)';
                        btnRegen.style.color = '#93c5fd';
                        btnRegen.textContent = '🔄 Regenerate';
                        btnRegen.onclick = () => regenerateStagedDay(day.date, day.day);

                        const btnPurge = document.createElement('button');
                        btnPurge.className = 'btn';
                        btnPurge.style.width = 'auto';
                        btnPurge.style.margin = '0';
                        btnPurge.style.padding = '0.3rem 0.7rem';
                        btnPurge.style.fontSize = '0.75rem';
                        btnPurge.style.background = 'rgba(239, 68, 68, 0.15)';
                        btnPurge.style.border = '1px solid rgba(239, 68, 68, 0.4)';
                        btnPurge.style.color = '#fca5a5';
                        btnPurge.textContent = '🗑️ Purge';
                        btnPurge.onclick = () => purgeStagedDay(day.date, day.day);

                        btnGroup.appendChild(btnAnnounce);
                        btnGroup.appendChild(btnRegen);
                        btnGroup.appendChild(btnPurge);
                        header.appendChild(btnGroup);
                        row.appendChild(header);

                        // Tables summary line
                        const tblList = document.createElement('div');
                        tblList.style.fontSize = '0.8rem';
                        tblList.style.color = 'var(--text-muted)';
                        tblList.style.display = 'flex';
                        tblList.style.flexWrap = 'wrap';
                        tblList.style.gap = '0.4rem';

                        day.tables.forEach(t => {
                            const pill = document.createElement('a');
                            pill.href = `https://www.pokernow.club/games/${t.game_id}`;
                            pill.target = '_blank';
                            pill.style.background = 'rgba(255,255,255,0.05)';
                            pill.style.border = '1px solid rgba(255,255,255,0.1)';
                            pill.style.borderRadius = '4px';
                            pill.style.padding = '0.15rem 0.45rem';
                            pill.style.color = '#cbd5e1';
                            pill.style.textDecoration = 'none';

                            let checkIcon = '';
                            if (day.last_health_check && Array.isArray(day.last_health_check.results)) {
                                const tRes = day.last_health_check.results.find(r => r.game_id === t.game_id);
                                if (tRes) {
                                    if (tRes.healthy) {
                                        checkIcon = '✓ ';
                                        if (tRes.probe_blocked || tRes.status_code === 403) {
                                            pill.style.border = '1px solid rgba(56, 189, 248, 0.35)';
                                            pill.title = `${tRes.reason || 'Age verified'} • Last checked: ${day.verified_at || 'Recently'}`;
                                        } else {
                                            pill.style.border = '1px solid rgba(16, 185, 129, 0.35)';
                                            pill.title = `Active & Healthy • Last verified: ${day.verified_at || 'Recently'}`;
                                        }
                                    } else {
                                        checkIcon = '⚠️ ';
                                        pill.style.border = '1px solid rgba(239, 68, 68, 0.6)';
                                        pill.style.color = '#fca5a5';
                                        pill.title = `Issue Detected: ${tRes.reason || 'Unhealthy'} • Checked: ${day.verified_at || 'Recently'}`;
                                    }
                                }
                            } else {
                                pill.title = 'Click to open table in Poker Now';
                            }

                            pill.textContent = `${checkIcon}${t.game_type.toUpperCase()} Table ${t.table_num} (${t.sb}/${t.bb})`;
                            tblList.appendChild(pill);
                        });
                        row.appendChild(tblList);

                        listContainer.appendChild(row);
                    });
                })
                .catch(e => console.error("Error loading staged queue:", e));
        }

        function triggerStageBatch() {
            const sel = document.getElementById('sel-stage-days');
            const days = parseInt(sel.value, 10) || 2;
            if (!confirm(`Are you ready to batch stage the next ${days} scheduled game night(s)?\n\nGoogle Chrome will open on your Mac Mini. You will only need to verify the Turnstile checkbox on Table 1, and the rest will configure sequentially.`)) {
                return;
            }
            fetch('/api/stage-batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ days })
            })
            .then(res => {
                if (res.ok) {
                    alert(`Batch staging started for the next ${days} game night(s)! Watch the live status indicator above.`);
                    updateDashboard();
                } else {
                    alert("Failed to start batch staging. A task may already be running.");
                }
            })
            .catch(err => alert("Error starting batch staging: " + err));
        }

        function triggerVerifyStaged() {
            const btn = document.getElementById('btn-verify-staged');
            btn.disabled = true;
            btn.textContent = 'Verifying...';
            fetch('/api/verify-staged', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            })
            .then(res => res.json())
            .then(data => {
                btn.disabled = false;
                btn.textContent = '🔍 Verify Links';
                alert("Health verification completed! Staged status refreshed.");
                updateStagedQueue();
            })
            .catch(err => {
                btn.disabled = false;
                btn.textContent = '🔍 Verify Links';
                alert("Error verifying links: " + err);
            });
        }

        function purgeStagedDay(dateStr, dayName) {
            if (!confirm(`Are you sure you want to purge staged tables for ${dayName ? dayName.toUpperCase() + ' ' : ''}(${dateStr})?\n\nThis will remove the day from the staging queue.`)) {
                return;
            }
            fetch('/api/purge-staged', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ date: dateStr })
            })
            .then(res => {
                if (res.ok) {
                    updateStagedQueue();
                } else {
                    alert("Failed to purge staged day.");
                }
            })
            .catch(err => alert("Error purging: " + err));
        }

        function purgeAllStaged() {
            if (!confirm("Are you sure you want to PURGE ALL staged games from the queue?")) {
                return;
            }
            fetch('/api/purge-staged', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ all: true })
            })
            .then(res => {
                if (res.ok) {
                    updateStagedQueue();
                } else {
                    alert("Failed to purge all.");
                }
            })
            .catch(err => alert("Error purging all: " + err));
        }

        function regenerateStagedDay(dateStr, dayName) {
            if (!confirm(`Regenerate tables for ${dayName ? dayName.toUpperCase() + ' ' : ''}(${dateStr})?\n\nThis will purge existing staged tables for this day and immediately launch Chrome to create fresh ones.`)) {
                return;
            }
            fetch('/api/regenerate-staged', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ date: dateStr })
            })
            .then(res => {
                if (res.ok) {
                    alert(`Regeneration started for ${dateStr}! Please check Chrome on your Mac Mini.`);
                    updateDashboard();
                } else {
                    alert("Failed to start regeneration. A task may already be running.");
                }
            })
            .catch(err => alert("Error regenerating: " + err));
        }

        function announceStagedDay(dateStr, dayName) {
            if (!confirm(`Send announcement email and table links to players now for ${dayName ? dayName.toUpperCase() + ' ' : ''}(${dateStr})?\n\nThis will dispatch the email and calendar invite immediately.`)) {
                return;
            }
            fetch('/api/announce-staged', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ date: dateStr })
            })
            .then(res => {
                if (res.ok) {
                    alert(`Announcement triggered for ${dateStr}! The email and calendar invite are being dispatched.`);
                    updateDashboard();
                } else {
                    alert("Failed to trigger announcement. Check server logs.");
                }
            })
            .catch(err => alert("Error dispatching announcement: " + err));
        }

        function restartServer() {
            if (!confirm("Are you sure you want to restart the Control Panel server process?")) {
                return;
            }
            const btn = document.getElementById('btn-restart-server');
            btn.disabled = true;
            btn.textContent = 'Restarting...';
            
            fetch('/api/restart', {
                method: 'POST'
            })
            .then(res => {
                if (res.ok) {
                    alert("Restart command sent. The page will reload automatically in 3 seconds.");
                    setTimeout(() => {
                        window.location.reload();
                    }, 3000);
                } else {
                    alert("Failed to send restart command.");
                    btn.disabled = false;
                    btn.textContent = 'Restart Server';
                }
            })
            .catch(err => {
                // Fetch request will likely fail/abort because the server killed itself to restart.
                // We treat this as success and reload.
                alert("Server is restarting. The page will reload automatically in 3 seconds.");
                setTimeout(() => {
                    window.location.reload();
                }, 3000);
            });
        }

        function triggerTask(taskName) {
            if (taskName === 'settlement') {
                const desc = document.getElementById('settlement-desc').value.trim();
                if (!desc) {
                    alert("Please enter a settlement description/date.");
                    updateDashboard();
                    return;
                }
                
                const rawInput = document.getElementById('settlement-games').value.trim();
                if (!rawInput) {
                    alert("Please enter Game URLs or Game IDs.");
                    updateDashboard();
                    return;
                }
                
                const parsedIds = [];
                const tokens = rawInput.split(/[\s,\n]+/);
                tokens.forEach(tok => {
                    let clean = tok.trim();
                    if (!clean) return;
                    if (clean.includes("/games/")) {
                        const parts = clean.split("/games/");
                        if (parts.length > 1) {
                            clean = parts[1].split(/[?#]/)[0];
                        }
                    }
                    // Strip any trailing formatting/special characters (like > from emails)
                    clean = clean.replace(/[^a-zA-Z0-9_-]/g, "");
                    if (clean && clean.startsWith("pgl") && clean.length >= 15) {
                        parsedIds.push(clean);
                    }
                });
                
                if (parsedIds.length === 0) {
                    alert("No valid game IDs could be parsed from your input.");
                    updateDashboard();
                    return;
                }

                const isTest = document.getElementById('chk-settlement-test').checked;
                
                document.getElementById('btn-announcer').disabled = true;
                document.getElementById('btn-settlement').disabled = true;
                
                const isDraft = document.getElementById('chk-settlement-draft').checked;
                fetch('/api/run-settlement', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        description: desc.trim(),
                        game_ids: parsedIds,
                        test: isTest,
                        draft: isDraft
                    })
                })
                .then(res => {
                    if (res.ok) {
                        alert(isDraft ? "Manual settlement draft saved successfully!" : (isTest ? "Manual settlement TEST run triggered successfully!" : "Manual settlement calculation triggered successfully!"));
                    } else {
                        alert("Failed to start settlement. Task is already running or conflict occurred.");
                    }
                    updateDashboard();
                })
                .catch(err => {
                    alert("Error triggering settlement: " + err);
                    updateDashboard();
                });
                
                return;
            }

            const endpoint = '/api/run-announcer';
            document.getElementById('btn-announcer').disabled = true;
            document.getElementById('btn-settlement').disabled = true;

            const isDraft = document.getElementById('chk-announcer-draft').checked;
            const isTest = document.getElementById('chk-announcer-test').checked;
            const dayVal = document.getElementById('sel-announcer-day').value;
            fetch(endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ draft: isDraft, test: isTest, day: dayVal })
            })
                .then(res => {
                    if (res.ok) {
                        updateDashboard();
                    } else {
                        alert("Failed to start task. Task is already running or conflict occurred.");
                    }
                })
                .catch(err => {
                    alert("Error triggering task: " + err);
                    updateDashboard();
                });
        }

        function copyConsole(id, btn) {
            const pre = document.getElementById(id);
            if (!pre) return;
            const text = pre.textContent;
            navigator.clipboard.writeText(text).then(() => {
                const originalText = btn.textContent;
                btn.textContent = 'Copied!';
                btn.style.color = 'var(--success)';
                btn.style.borderColor = 'var(--success)';
                setTimeout(() => {
                    btn.textContent = originalText;
                    btn.style.color = '';
                    btn.style.borderColor = '';
                }, 2000);
            }).catch(err => {
                console.error('Failed to copy text: ', err);
            });
        }

        function toggleCollapsible(contentId, headerId) {
            const content = document.getElementById(contentId);
            const header = document.getElementById(headerId);
            if (content.style.display === 'block') {
                content.style.display = 'none';
                header.classList.remove('active');
            } else {
                content.style.display = 'block';
                header.classList.add('active');
                if (contentId === 'schedule-editor') {
                    loadSchedule();
                } else if (contentId === 'execution-editor') {
                    loadExecutionTimes();
                } else if (contentId === 'adhoc-launcher') {
                    initAdhocBuilder();
                }
            }
        }

        function loadExecutionTimes() {
            fetch('/api/execution-times')
                .then(res => res.json())
                .then(data => {
                    document.getElementById('time-setup').value = data.setup_time || '17:00';
                    document.getElementById('time-settlement').value = data.settlement_time || '08:00';
                })
                .catch(err => console.error("Error loading execution times:", err));
        }

        function saveExecutionTimes() {
            const setup_time = document.getElementById('time-setup').value;
            const settlement_time = document.getElementById('time-settlement').value;
            
            const btn = document.getElementById('btn-save-times');
            btn.disabled = true;
            btn.textContent = 'Saving...';
            
            fetch('/api/execution-times', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ setup_time, settlement_time })
            })
            .then(res => res.json())
            .then(data => {
                btn.disabled = false;
                btn.textContent = 'Save Execution Times';
                if (data.success) {
                    alert("Execution times successfully updated and saved to macOS!");
                } else {
                    alert("Failed to save execution times. Check server logs.");
                }
            })
            .catch(err => {
                btn.disabled = false;
                btn.textContent = 'Save Execution Times';
                alert("Error saving execution times: " + err);
            });
        }

        const ALL_DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];

        function loadSchedule() {
            fetch('/api/schedule')
                .then(res => res.json())
                .then(schedule => {
                    const container = document.getElementById('schedule-container');
                    container.innerHTML = '';
                    
                    ALL_DAYS.forEach(day => {
                        const panel = document.createElement('div');
                        panel.className = 'day-panel';
                        
                        // Normalize: support both old (array) and new (object with .tables) formats
                        const dayConfig = schedule[day];
                        const tables = Array.isArray(dayConfig) ? dayConfig : (dayConfig && dayConfig.tables ? dayConfig.tables : []);
                        const setupTime = (dayConfig && dayConfig.setup_time) ? dayConfig.setup_time : '17:00';
                        const settlementTime = (dayConfig && dayConfig.settlement_time) ? dayConfig.settlement_time : '08:00';
                        const isEnabled = tables.length > 0;
                        
                        const title = document.createElement('div');
                        title.className = 'day-title';
                        title.innerHTML = `<span>${day}</span>`;
                        panel.appendChild(title);

                        // Time pickers — only shown when day has tables
                        const timesDiv = document.createElement('div');
                        timesDiv.id = `times-${day}`;
                        timesDiv.style.cssText = 'display:' + (isEnabled ? 'flex' : 'none') + '; gap:1rem; margin:0.6rem 0 0.5rem; flex-wrap:wrap; align-items:center;';
                        timesDiv.innerHTML = `
                            <div style="display:flex;align-items:center;gap:0.4rem;flex:1;min-width:160px;">
                                <label style="font-size:0.75rem;color:var(--text-muted);white-space:nowrap;">📧 Email & Setup @</label>
                                <input type="time" id="setup-time-${day}" value="${setupTime}"
                                    style="background:rgba(0,0,0,0.3);color:#fff;border:1px solid var(--border-color);padding:0.3rem 0.5rem;border-radius:4px;font-family:monospace;font-size:0.85rem;width:110px;">
                            </div>
                            <div style="display:flex;align-items:center;gap:0.4rem;flex:1;min-width:160px;">
                                <label style="font-size:0.75rem;color:var(--text-muted);white-space:nowrap;">💰 Settles tmw @</label>
                                <input type="time" id="settle-time-${day}" value="${settlementTime}"
                                    style="background:rgba(0,0,0,0.3);color:#fff;border:1px solid var(--border-color);padding:0.3rem 0.5rem;border-radius:4px;font-family:monospace;font-size:0.85rem;width:110px;">
                            </div>
                        `;
                        panel.appendChild(timesDiv);
                        
                        const gamesDiv = document.createElement('div');
                        gamesDiv.className = 'day-games';
                        gamesDiv.id = `games-${day}`;
                        panel.appendChild(gamesDiv);
                        
                        const addBtn = document.createElement('button');
                        addBtn.className = 'btn-add-game';
                        addBtn.textContent = '+ Add Table';
                        addBtn.onclick = () => {
                            addScheduleGame(day);
                            document.getElementById(`times-${day}`).style.display = 'flex';
                        };
                        panel.appendChild(addBtn);
                        
                        container.appendChild(panel);

                        // Populate existing tables
                        tables.forEach(g => addScheduleGame(day, g.type, g.sb, g.bb));
                    });
                })
                .catch(err => console.error("Error loading schedule:", err));
        }

        function moveGameRow(button, direction) {
            const row = button.closest('.game-row');
            if (!row) return;
            const parent = row.parentNode;
            if (!parent) return;
            
            if (direction === -1) {
                const prev = row.previousElementSibling;
                if (prev) {
                    parent.insertBefore(row, prev);
                }
            } else if (direction === 1) {
                const next = row.nextElementSibling;
                if (next) {
                    parent.insertBefore(next, row);
                }
            }
        }

        function addScheduleGame(day, type="nlh", sb="0.25", bb="0.50") {
            const gamesDiv = document.getElementById(`games-${day}`);
            if (!gamesDiv) return;
            
            const row = document.createElement('div');
            row.className = 'game-row';
            
            row.innerHTML = `
                <select class="input-small game-type">
                    <option value="nlh" ${type === 'nlh' ? 'selected' : ''}>NLH</option>
                    <option value="plo" ${type === 'plo' ? 'selected' : ''}>PLO</option>
                    <option value="plo8" ${type === 'plo8' ? 'selected' : ''}>PLO8</option>
                </select>
                <input type="text" class="input-small input-stakes game-sb" placeholder="SB" value="${sb}">
                <span style="font-size:0.8rem;color:var(--text-muted);"> / </span>
                <input type="text" class="input-small input-stakes game-bb" placeholder="BB" value="${bb}">
                <button class="btn-reorder" onclick="moveGameRow(this, -1)" title="Move table up">▲</button>
                <button class="btn-reorder" onclick="moveGameRow(this, 1)" title="Move table down">▼</button>
                <button class="btn-icon" onclick="this.parentElement.remove(); if(!document.getElementById('games-${day}').children.length) document.getElementById('times-${day}').style.display='none';" title="Remove game">✕</button>
            `;
            gamesDiv.appendChild(row);
        }

        function saveSchedule() {
            const newSchedule = {};
            
            ALL_DAYS.forEach(day => {
                const gamesDiv = document.getElementById(`games-${day}`);
                if (!gamesDiv) return;
                
                const rows = gamesDiv.getElementsByClassName('game-row');
                if (rows.length > 0) {
                    const tables = [];
                    Array.from(rows).forEach(row => {
                        const type = row.querySelector('.game-type').value;
                        const sb = row.querySelector('.game-sb').value.trim();
                        const bb = row.querySelector('.game-bb').value.trim();
                        if (type && sb && bb) {
                            tables.push({ type, sb, bb });
                        }
                    });
                    const setupTimeEl = document.getElementById(`setup-time-${day}`);
                    const settleTimeEl = document.getElementById(`settle-time-${day}`);
                    newSchedule[day] = {
                        setup_time: setupTimeEl ? setupTimeEl.value : '17:00',
                        settlement_time: settleTimeEl ? settleTimeEl.value : '08:00',
                        tables: tables
                    };
                }
            });
            
            fetch('/api/schedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(newSchedule)
            })
            .then(res => {
                if (res.ok) {
                    alert("Schedule saved! Automation times updated.");
                    loadSchedule();
                } else {
                    alert("Failed to save schedule.");
                }
            })
            .catch(err => alert("Error saving schedule: " + err));
        }

        function initAdhocBuilder() {
            const container = document.getElementById('adhoc-tables-container');
            if (container.children.length === 0) {
                addAdhocRow();
            }
        }

        function addAdhocRow(type="nlh", sb="0.25", bb="0.50") {
            const container = document.getElementById('adhoc-tables-container');
            const row = document.createElement('div');
            row.className = 'game-row';
            
            row.innerHTML = `
                <select class="input-small adhoc-type">
                    <option value="nlh" ${type === 'nlh' ? 'selected' : ''}>NLH</option>
                    <option value="plo" ${type === 'plo' ? 'selected' : ''}>PLO</option>
                    <option value="plo8" ${type === 'plo8' ? 'selected' : ''}>PLO8</option>
                </select>
                <input type="text" class="input-small input-stakes adhoc-sb" placeholder="SB" value="${sb}">
                <span style="font-size:0.8rem;color:var(--text-muted);">/</span>
                <input type="text" class="input-small input-stakes adhoc-bb" placeholder="BB" value="${bb}">
                <button class="btn-icon" onclick="this.parentElement.remove()" title="Remove table">✕</button>
            `;
            container.appendChild(row);
        }


        function toggleSkipSchedule() {
            const isSkipped = document.getElementById('chk-skip-schedule').checked;
            fetch('/api/toggle-skip-schedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ skip: isSkipped })
            })
            .then(res => res.json())
            .then(data => {
                if (data.success) {
                    updateDashboard();
                } else {
                    alert('Error toggling kill switch');
                    document.getElementById('chk-skip-schedule').checked = !isSkipped;
                }
            })
            .catch(err => {
                alert('Network error');
                document.getElementById('chk-skip-schedule').checked = !isSkipped;
            });
        }

        function launchAdhoc() {
            const container = document.getElementById('adhoc-tables-container');
            const rows = container.getElementsByClassName('game-row');
            
            if (rows.length === 0) {
                alert("Please add at least one table before launching.");
                return;
            }
            
            const adhocConfig = [];
            let isValid = true;
            
            Array.from(rows).forEach(row => {
                const type = row.querySelector('.adhoc-type').value;
                const sb = row.querySelector('.adhoc-sb').value.trim();
                const bb = row.querySelector('.adhoc-bb').value.trim();
                
                if (!type || !sb || !bb) {
                    isValid = false;
                } else {
                    adhocConfig.push({ type, sb, bb });
                }
            });
            
            if (!isValid) {
                alert("Please fill in type, SB, and BB for all tables.");
                return;
            }
            
            // Disable launch button and announcer button optimistically
            document.getElementById('btn-launch-adhoc').disabled = true;
            document.getElementById('btn-announcer').disabled = true;
            
            const isDraft = document.getElementById('chk-adhoc-draft').checked;
            fetch('/api/run-adhoc', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    config: adhocConfig,
                    draft: isDraft
                })
            })
            .then(res => {
                if (res.ok) {
                    alert(isDraft ? "Ad-hoc table creation draft saved successfully!" : "Ad-hoc game night creation launched successfully!");
                    document.getElementById('announcer-stderr-container').classList.remove('stale-log-box');
                    document.getElementById('btn-launch-adhoc').disabled = false;
                } else {
                    alert("Failed to launch ad-hoc task. Another announcer/settlement task may be running.");
                    document.getElementById('btn-launch-adhoc').disabled = false;
                }
                updateDashboard();
            })
            .catch(err => {
                alert("Error launching task: " + err);
                document.getElementById('btn-launch-adhoc').disabled = false;
                updateDashboard();
            });
        }

        function approveDraft() {
            if (!confirm("Are you sure you want to send this pending email now?")) return;
            fetch('/api/approve-email', { method: 'POST' })
                .then(res => {
                    if (res.ok) {
                        alert("Pending email approved and sent!");
                    } else {
                        alert("Failed to send pending email. Make sure another task isn't running.");
                    }
                    updateDashboard();
                })
                .catch(err => {
                    alert("Error approving email: " + err);
                    updateDashboard();
                });
        }

        function discardDraft() {
            if (!confirm("Are you sure you want to discard this pending email draft?")) return;
            fetch('/api/discard-email', { method: 'POST' })
                .then(res => {
                    if (res.ok) {
                        alert("Pending email draft discarded.");
                    } else {
                        alert("Failed to discard pending email draft.");
                    }
                    updateDashboard();
                })
                .catch(err => {
                    alert("Error discarding email: " + err);
                    updateDashboard();
                });
        }

        function killTask(taskName) {
            if (!confirm(`Are you sure you want to stop/kill the running ${taskName} task?`)) return;
            fetch('/api/kill-task', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ task: taskName })
            })
            .then(res => {
                if (res.ok) {
                    alert(`The ${taskName} task has been stopped.`);
                } else {
                    alert(`Failed to stop the ${taskName} task.`);
                }
                updateDashboard();
            })
            .catch(err => {
                alert("Error stopping task: " + err);
                updateDashboard();
            });
        }

        function acknowledgeError(errorId) {
            fetch('/api/acknowledge-error', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: errorId })
            })
            .then(res => res.json())
            .then(data => {
                if (data.success) {
                    updateDashboard();
                } else {
                    alert('Failed to acknowledge error.');
                }
            })
            .catch(err => {
                console.error(err);
                alert('Error acknowledging error.');
            });
        }

        function copyTextToClipboard(text) {
            navigator.clipboard.writeText(text).then(() => {
                showToast(`Copied "${text}" to clipboard!`);
            }).catch(err => {
                console.error('Could not copy text: ', err);
                alert(`Nickname: ${text}`);
            });
        }

        function showToast(message) {
            let toast = document.getElementById('toast-notification');
            if (!toast) {
                toast = document.createElement('div');
                toast.id = 'toast-notification';
                toast.style.position = 'fixed';
                toast.style.bottom = '30px';
                toast.style.left = '50%';
                toast.style.transform = 'translateX(-50%)';
                toast.style.background = 'rgba(16, 185, 129, 0.95)';
                toast.style.border = '1px solid rgba(16, 185, 129, 0.4)';
                toast.style.color = '#fff';
                toast.style.padding = '0.6rem 1.2rem';
                toast.style.borderRadius = '30px';
                toast.style.fontSize = '0.85rem';
                toast.style.fontWeight = '600';
                toast.style.boxShadow = '0 10px 25px rgba(0,0,0,0.4)';
                toast.style.zIndex = '9999';
                toast.style.backdropFilter = 'blur(8px)';
                toast.style.transition = 'opacity 0.3s ease, transform 0.3s ease';
                document.body.appendChild(toast);
            }
            toast.textContent = message;
            toast.style.display = 'block';
            toast.style.opacity = '1';
            toast.style.transform = 'translateX(-50%) translateY(0)';
            setTimeout(() => {
                toast.style.opacity = '0';
                toast.style.transform = 'translateX(-50%) translateY(10px)';
                setTimeout(() => {
                    toast.style.display = 'none';
                }, 300);
            }, 2500);
        }

        const PIN_HASH = "{{ADMIN_PIN_HASH}}";
        
        function initAdminLock() {
            const systemLogsCard = document.getElementById('admin-logs-card');
            const pinRequiredForSystem = localStorage.getItem('system_logs_pin_required') === 'true';
            
            // Sync checkbox checked state if present
            const chkSystem = document.getElementById('chk-system-logs-pin');
            if (chkSystem) {
                chkSystem.checked = pinRequiredForSystem;
            }

            const isLocked = PIN_HASH && (sessionStorage.getItem('admin_unlocked') !== 'true');

            // System Logs Hiding Toggle logic
            if (systemLogsCard) {
                if (pinRequiredForSystem && isLocked) {
                    systemLogsCard.style.display = 'none';
                } else {
                    systemLogsCard.style.display = 'block';
                }
            }

            // Admin Activity Logs lock logic
            const activityOverlay = document.getElementById('activity-pin-overlay');
            const activityContent = document.getElementById('admin-activity-content');
            if (activityOverlay && activityContent) {
                if (isLocked) {
                    activityOverlay.style.display = 'block';
                    activityContent.style.display = 'none';
                } else {
                    activityOverlay.style.display = 'none';
                    activityContent.style.display = 'block';
                }
            }

            // Stats Database link visibility logic
            const statsLinks = document.querySelectorAll('.admin-stats-link');
            statsLinks.forEach(el => {
                el.style.display = isLocked ? 'none' : 'inline-flex';
            });
        }

        function loadAdminActivityLogs() {
            fetch('/api/activity-logs')
                .then(r => r.json())
                .then(data => {
                    const tbody = document.getElementById('admin-activity-table-body');
                    if (!tbody) return;
                    tbody.innerHTML = '';
                    if (!data.logs || data.logs.length === 0) {
                        tbody.innerHTML = '<tr><td colspan="5" style="padding: 15px; text-align: center; color: #94a3b8;">No activity logged yet.</td></tr>';
                        return;
                    }
                    data.logs.forEach(log => {
                        const tr = document.createElement('tr');
                        tr.style.borderBottom = '1px solid rgba(255,255,255,0.05)';
                        tr.style.color = '#e2e8f0';
                        
                        const tdTime = document.createElement('td');
                        tdTime.style.padding = '8px';
                        tdTime.style.whiteSpace = 'nowrap';
                        tdTime.textContent = log.time;
                        
                        const tdAdmin = document.createElement('td');
                        tdAdmin.style.padding = '8px';
                        tdAdmin.style.color = '#a5b4fc';
                        tdAdmin.textContent = log.email;
                        
                        const tdAction = document.createElement('td');
                        tdAction.style.padding = '8px';
                        tdAction.style.fontWeight = '600';
                        if (log.action.includes('login') || log.action.includes('Login')) {
                            tdAction.style.color = '#34d399';
                        } else if (log.action.includes('logout') || log.action.includes('Logout')) {
                            tdAction.style.color = '#f87171';
                        } else {
                            tdAction.style.color = '#60a5fa';
                        }
                        tdAction.textContent = log.action;
                        
                        const tdDetails = document.createElement('td');
                        tdDetails.style.padding = '8px';
                        tdDetails.textContent = log.details || '-';
                        
                        const tdIp = document.createElement('td');
                        tdIp.style.padding = '8px';
                        tdIp.style.color = '#94a3b8';
                        tdIp.textContent = log.ip || '-';
                        
                        tr.appendChild(tdTime);
                        tr.appendChild(tdAdmin);
                        tr.appendChild(tdAction);
                        tr.appendChild(tdDetails);
                        tr.appendChild(tdIp);
                        tbody.appendChild(tr);
                    });
                })
                .catch(err => console.error("Error loading admin logs:", err));
        }
        
        async function sha256(message) {
            const msgBuffer = new TextEncoder().encode(message);
            const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
            const hashArray = Array.from(new Uint8Array(hashBuffer));
            const hashHex = hashArray.map(b => b.toString(16).padStart(2, '0')).join('');
            return hashHex;
        }
        
        async function unlockAdminLogs() {
            const inputVal = document.getElementById('admin-pin-input').value;
            const errorMsg = document.getElementById('pin-error-msg');
            
            const hash = await sha256(inputVal);
            if (hash === PIN_HASH) {
                sessionStorage.setItem('admin_unlocked', 'true');
                errorMsg.style.display = 'none';
                initAdminLock();
                updateDashboard();
                if (typeof loadAdminActivityLogs === 'function') {
                    loadAdminActivityLogs();
                }
            } else {
                errorMsg.style.display = 'block';
                document.getElementById('admin-pin-input').value = '';
                document.getElementById('admin-pin-input').focus();
            }
        }
        
        function toggleSystemLogsPin(checkbox) {
            localStorage.setItem('system_logs_pin_required', checkbox.checked ? 'true' : 'false');
            initAdminLock();
        }
        
        function checkPinInput(event) {
            if (event.key === 'Enter') {
                unlockAdminLogs();
            }
        }

        window.addEventListener('DOMContentLoaded', () => {
            initAdminLock();
            const today = new Date();
            const yesterday = new Date(today);
            yesterday.setDate(today.getDate() - 1);
            
            const yyyy = yesterday.getFullYear();
            let mm = yesterday.getMonth() + 1;
            let dd = yesterday.getDate();
            
            if (dd < 10) dd = '0' + dd;
            if (mm < 10) mm = '0' + mm;
            
            const yearShort = String(yyyy).substring(2);
            document.getElementById('settlement-desc').value = `${mm}${dd}${yearShort}`;
        });

        // Periodically refresh dashboard every 2 seconds
        setInterval(updateDashboard, 2000);
        updateDashboard();
    </script>
</body>
</html>
"""
        return html.replace("{{ADMIN_PIN_HASH}}", pin_hash).replace("{{DEPLOY_STR}}", deploy_str).replace("{{VERSION_STR}}", version_str)

def main():
    server_address = ("", PORT)
    httpd = HTTPServer(server_address, WebUIHandler)
    print(f"[WebUI] Server running at http://localhost:{PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[WebUI] Stopping server...")
        httpd.server_close()

if __name__ == "__main__":
    main()
