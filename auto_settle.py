import os
import sys
import json
import socket
import smtplib
import subprocess
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    import urllib3.util.connection as urllib3_cn
    urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
except ImportError:
    pass

def send_email(subject, html_content):
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    sender = os.environ.get("EMAIL_SENDER")
    password = os.environ.get("EMAIL_PASSWORD")
    receiver = os.environ.get("EMAIL_RECEIVER")
    email_from = os.environ.get("EMAIL_FROM", f"LCR Admins <{sender}>")
    reply_to = os.environ.get("EMAIL_REPLY_TO", "noreply@lcr-poker.com")

    if not all([sender, password, receiver]):
        print("Skipping email settlement: EMAIL_SENDER, EMAIL_PASSWORD, or EMAIL_RECEIVER not set in environment.")
        return False

    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From'] = email_from
    msg['To'] = receiver
    msg['Reply-To'] = reply_to

    # Use HTML content directly since pokernow_settlement produces rich HTML
    part = MIMEText(html_content, 'html')
    msg.attach(part)

    try:
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_host, smtp_port)
        else:
            server = smtplib.SMTP(smtp_host, smtp_port)
            server.starttls()
            
        server.login(sender, password)
        server.sendmail(sender, receiver, msg.as_string())
        server.quit()
        print(f"Settlement email sent successfully to {receiver}")
        return True
    except Exception as e:
        print(f"Error sending email: {e}")
        return False

def post_to_discord(subject, html_content):
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        return False

    import requests
    # HTML doesn't look good directly on Discord, so let's strip HTML tags or format simply
    # For Discord, we can parse the HTML lines and extract the pre block text if possible
    text_content = html_content
    if "<pre>" in html_content and "</pre>" in html_content:
        pre_content = html_content.split("<pre>")[1].split("</pre>")[0]
        # Clean HTML links for markdown
        import re
        # Convert <a href="...">name</a> to [name](href)
        pre_content = re.sub(r'<a href="([^"]+)">([^<]+)</a>', r'[\2](\1)', pre_content)
        text_content = f"**{subject}**\n\n```\n{pre_content}\n```"
    else:
        text_content = f"**{subject}**\n\n{text_content}"

    payload = {
        "content": text_content
    }
    try:
        response = requests.post(webhook_url, json=payload, timeout=10)
        response.raise_for_status()
        print("Discord settlement posted successfully.")
        return True
    except Exception as e:
        print(f"Error posting settlement to Discord: {e}")
        return False

def load_env():
    env_file = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_file):
        with open(env_file, "r") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    if "=" in line:
                        key, val = line.split("=", 1)
                        os.environ[key.strip()] = val.strip().strip('"').strip("'")

def sync_to_google_drive():
    working_dir = os.path.dirname(os.path.abspath(__file__))
    drive_path = os.environ.get("GOOGLE_DRIVE_PATH")
    if not drive_path:
        print("Skipping Google Drive backup: GOOGLE_DRIVE_PATH not set in environment.")
        return
    if not os.path.exists(drive_path):
        print(f"Skipping Google Drive backup: path {drive_path} does not exist.")
        return
    
    print("\nBacking up files to Google Drive...")
    src = working_dir + "/"
    cmd = [
        "rsync", "-av", "--delete",
        "--exclude=chrome-profile",
        "--exclude=.git",
        src,
        drive_path + "/"
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("Backup to Google Drive completed successfully.")
    except Exception as e:
        print(f"Warning: Failed to back up files to Google Drive: {e}")

def main():
    import datetime
    print(f"\n=== Execution Started: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")
    load_env()
    # 1. Sync player mapping first
    print("Step 1: Syncing player database...")
    subprocess.run([sys.executable, "sync_players.py"], check=True)

    # 2. Check CLI overrides
    game_ids = []
    description = ""
    settle_date = None
    args = sys.argv[1:]
    is_manual_override = False
    
    if "--game_ids" in args:
        is_manual_override = True
        idx = args.index("--game_ids")
        for arg in args[idx+1:]:
            if arg.startswith("-"):
                break
            game_ids.append(arg)
            
    if "--description" in args:
        # Only treat as manual override if --game_ids is also specified
        idx = args.index("--description")
        if idx + 1 < len(args):
            description = args[idx+1]

    if not is_manual_override:
        if not os.path.exists("last_created_games.json"):
            print("Error: last_created_games.json does not exist. No games recorded for settlement.")
            sys.exit(1)

        with open("last_created_games.json", "r") as f:
            game_history = json.load(f)

        # Prevent reconciling outdated games (e.g. if the previous night's game run failed)
        yesterday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        game_date = game_history.get("date")
        settle_date = game_date
        if game_date != yesterday and "--force" not in sys.argv:
            print(f"Skipping settlement: Last created game date ({game_date}) does not match yesterday's date ({yesterday}).")
            print("To force settlement of older games, run with: python3 auto_settle.py --force")
            return

        game_ids = game_history.get("game_ids", [])
        if not description:  # only fallback if not already provided
            description = game_history.get("description", "")
            
    if not game_ids:
        print("Error: No game IDs provided or found in last_created_games.json.")
        sys.exit(1)

    print(f"Step 2: Calculating settlement for games: {game_ids} with desc {description}")
    
    settle_cmd = [
        sys.executable,
        "pokernow_settlement.py",
        "--description", description,
        "--game_ids"
    ] + game_ids

    # Run the settlement script
    result = subprocess.run(settle_cmd, capture_output=True, text=True)
    print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)

    if result.returncode != 0:
        error_details = result.stderr.strip() if result.stderr else result.stdout.strip()
        raise RuntimeError(f"Settlement calculation failed. pokernow_settlement.py exited with code {result.returncode}.\n\nSubprocess Output:\n{error_details}")

    # 3. Read generated HTML report
    report_file = f"./output/settlement_{description}.html"
    if not os.path.exists(report_file):
        report_file = "./output/settlement.html"
        if not os.path.exists(report_file):
            raise FileNotFoundError("Error: Settlement report file not found in ./output/")

    with open(report_file, "r", encoding="utf-8") as f:
        report_html = f.read()

    # Clean report for stdout display (so the admin can copy-paste from the Web UI log console)
    import re
    clean_text = report_html
    # Remove HTML link tags like <a href="...">text</a> -> text
    clean_text = re.sub(r'<a\s+[^>]*>([^<]+)</a>', r'\1', clean_text)
    # Remove other tags like <h4>, </pre>, etc.
    clean_text = re.sub(r'<[^>]+>', '', clean_text)
    print("\n" + "="*50)
    print(" PRINTABLE SETTLEMENT OUTPUT FOR COPY-PASTE:")
    print("="*50)
    print(clean_text.strip())
    print("="*50 + "\n")

    feedback_html = "<p style=\"font-size: 0.9rem; color: #666; border-top: 1px solid #ddd; padding-top: 10px; margin-top: 20px;\">For any issues, questions, suggestions, or things we can improve on, please send feedback to <a href=\"mailto:lcr-poker-admins@gmail.com\">lcr-poker-admins@gmail.com</a>.</p>"
    report_html += feedback_html

    subject = f"Poker Settlement Payouts - {description}"
    
    # 4. Email/Discord the report
    if "--no-email" in args or "--test" in args:
        print("\n[TEST MODE] Skipped sending emails and Discord notifications.")
    elif "--draft" in args:
        draft_data = {
            "type": "settlement",
            "subject": subject,
            "html_content": report_html,
            "text_content": clean_text
        }
        with open("pending_email.json", "w") as f:
            json.dump(draft_data, f, indent=4)
        print("\n=== Email Draft Saved: Awaiting Approval ===")
    else:
        send_email(subject, report_html)
        post_to_discord(subject, report_html)

    # 5. Automatically self-clean completed game night from staging queue
    try:
        import stage_manager
        if settle_date:
            stage_manager.purge_staged_day(settle_date)
            print(f"[AutoSettle] Purged settled game date {settle_date} from staged games queue.")
        stage_manager.prune_completed_staged_games()
    except Exception as e:
        print(f"[AutoSettle] Note: Staged games queue cleanup skipped or failed: {e}")
    
    # Automatically backup outputs to Google Drive
    sync_to_google_drive()

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        import datetime
        error_msg = traceback.format_exc()
        print(f"\n=== Error Occurred: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===", file=sys.stderr)
        print(error_msg, file=sys.stderr)
        
        load_env()
        sync_to_google_drive()
        
        admin_email = os.environ.get("EMAIL_SENDER")
        if admin_email:
            # 1. Send the basic error email to the admin group
            subject = f"ALERT: Poker Settlement Failed ({datetime.datetime.now().strftime('%Y-%m-%d')})"
            basic_html = f"<h3>Poker Settlement Failed</h3><p>The morning settlement task encountered an error:</p><pre style='color: red; padding: 10px; background: #f9f9f9; border: 1px solid #ccc;'>{error_msg}</pre>"
            
            original_receiver = os.environ.get("EMAIL_RECEIVER")
            os.environ["EMAIL_RECEIVER"] = admin_email
            send_email(subject, basic_html)
            
            # 2. Send the verbose instructions specifically to Greg
            greg_subject = f"ACTION REQUIRED: Poker Settlement Failed ({datetime.datetime.now().strftime('%Y-%m-%d')})"
            greg_html = f"""
            <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; color: #333;">
                <h2 style="color: #ef4444;">🚨 Poker Settlement Failed</h2>
                <p>The morning automatic settlement task encountered a critical error and could not complete.</p>
                
                <div style="background: #f8fafc; border-left: 4px solid #3b82f6; padding: 15px; margin: 20px 0;">
                    <h3 style="margin-top: 0; color: #1e3a8a;">Next Steps for Greg:</h3>
                    <ol style="margin-bottom: 0;">
                        <li>Review the detailed technical stack trace below to identify the issue.</li>
                        <li>Open the <strong><a href="http://localhost:8080">Poker Now Control Panel</a></strong> (accessible via Tailscale IP on port 8080).</li>
                        <li>Look at the <strong>System Logs</strong> section. The <em>Diagnostic Advisor</em> will automatically provide triaged recovery steps.</li>
                        <li>If this is a <strong>missing player alias/nickname error</strong>, the Control Panel provides a 1-click clipboard copy button to easily paste the raw nickname directly into the Venmo mappings spreadsheet.</li>
                    </ol>
                </div>
                
                <p><strong>Technical Error Details:</strong></p>
                <pre style="color: #b91c1c; padding: 15px; background: #fef2f2; border: 1px solid #f87171; overflow-x: auto; font-size: 12px; border-radius: 4px;">{error_msg}</pre>
            </div>
            """
            os.environ["EMAIL_RECEIVER"] = "gregchew@gmail.com"
            send_email(greg_subject, greg_html)
            
            # Restore original receiver
            if original_receiver:
                os.environ["EMAIL_RECEIVER"] = original_receiver
            else:
                del os.environ["EMAIL_RECEIVER"]
        sys.exit(1)
