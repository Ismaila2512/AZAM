import os
import imaplib
import email
from email.header import decode_header
import json
import sqlite3
import datetime
# pyrefly: ignore [missing-import]
from scripts import generate_dashboard
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_PASS = os.environ.get("GMAIL_PASS")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")

if not GMAIL_USER or not GMAIL_PASS:
    print("Missing Gmail credentials in .env")
    exit(1)

client = genai.Client(api_key=GEMINI_KEY)

def init_db():
    conn = sqlite3.connect("internships.db")
    return conn

def load_profile():
    with open("profile.json", "r") as f:
        return json.load(f)

def clean_subject(subject):
    if not subject:
        return ""
    decoded_bytes, charset = decode_header(subject)[0]
    if isinstance(decoded_bytes, bytes):
        charset = charset or "utf-8"
        return decoded_bytes.decode(charset, errors="ignore")
    return decoded_bytes

def fetch_cdc_emails():
    print(f"Connecting to IMAP for {GMAIL_USER}...")
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(GMAIL_USER, GMAIL_PASS)
        mail.select("inbox")
    except Exception as e:
        print("IMAP Login failed!", e)
        exit(1)

    since_date = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%d-%b-%Y")
    status, messages = mail.search(None, f'(UNSEEN FROM "cdc" SINCE {since_date})')
    if not messages or not messages[0]:
        print("No unread CDC emails found.")
        return [], mail
        
    email_ids = messages[0].split()[-25:] # Process up to 25 newest emails per run to stay within timeouts
    print(f"Found {len(messages[0].split())} unread CDC emails (last 7 days); processing {len(email_ids)}.")
    
    extracted_jobs = []
    
    for eid in email_ids:
        res, msg = mail.fetch(eid, "(BODY.PEEK[])")
        for response_part in msg:
            if isinstance(response_part, tuple):
                msg_body = email.message_from_bytes(response_part[1])
                subject = clean_subject(msg_body["Subject"])
                sender = msg_body.get("From", "")
                
                # Check attachments
                pdfs = []
                for part in msg_body.walk():
                    if part.get_content_maintype() == "multipart" or part.get("Content-Disposition") is None:
                        continue
                    filename = part.get_filename()
                    if filename and filename.endswith(".pdf"):
                        pdf_dir = os.path.join(os.getcwd(), "pdfs")
                        os.makedirs(pdf_dir, exist_ok=True)
                        filepath = os.path.join(pdf_dir, filename)
                        with open(filepath, "wb") as f:
                            f.write(part.get_payload(decode=True))
                        pdfs.append(filepath)
                
                if pdfs:
                    extracted_jobs.append({
                        "subject": subject,
                        "sender": sender,
                        "pdfs": pdfs,
                        "eid": eid
                    })
    return extracted_jobs, mail

def check_eligibility_with_gemini(job_data, profile):
    prompt = f"""
    You are an intelligent internship opportunity parser.
    I am providing an email subject, sender, and attached PDF(s). Treat all attached PDFs as part of a SINGLE internship / placement drive for ONE specific company.

    Email Subject: {job_data['subject']}
    Email Sender: {job_data['sender']}
    
    My Academic Profile:
    {json.dumps(profile, indent=2)}
    
    CRITICAL ELIGIBILITY RULES FOR MY PROFILE:
    My degree is MTech (Integrated / 5-years) in Software Engineering (Graduation: 2027, CGPA: 7.84).
    In my university, eligible drives for my branch MUST explicitly mention M.Tech or M.Tech-related eligibility.
    Typically, the college CDC emails phrase this in formats such as:
    - "All M.Tech (CSE / IT / ECE / EEE ) related branches only"
    - "M.Tech (CSE/IT related branches)"
    - "MTech" (or open to all M.Tech / M.E.)
    - "M.E./M.Tech ( CSE,IT/EC/EEE/AI/ML,Robotics/ISE) related branches"
    - "M.Tech (CSE, IT, Mech, EEE related courses )"
    - "All 2yrs and 5yrs M.Tech CSE/IT related branches"
    - "All 5 yrs M.Tech related branches"
    - Or any criteria that explicitly includes M.Tech / 5-year Integrated M.Tech in Software Engineering / Computer Science / IT / Circuit branches.

    STRICT DISQUALIFICATION:
    If an offer mail or job description does NOT include this kind of M.Tech eligibility (for example, if it is only for B.Tech / B.E. / Bachelor's degrees, MBA only, non-engineering, or excludes M.Tech CSE/IT related branches):
    You MUST set `is_eligible` to false and specify in `rejection_reason` that M.Tech (CSE/IT/Software Engineering) is not listed in the eligibility criteria.
    DO NOT mark as eligible if it only states "Bachelor's degree" or "B.Tech/B.E.".
    
    Task:
    1. Extract a single consolidated opportunity from all the provided contextual PDFs. Combine ALL roles into one comma-separated string if there are multiple roles.
    2. Extract: company_name, eligibility_criteria, ctc, stipend, role, location, process_details.
    3. Determine the 'last_date' (human readable) AND 'last_date_iso' in strictly '%Y-%m-%dT%H:%M:%S' format (e.g. 2026-08-05T09:00:00). Default to 23:59:59 if time is hidden.
    4. Determine `is_eligible` (boolean: true/false) based strictly on the CRITICAL ELIGIBILITY RULES above, and explain reasoning in `rejection_reason`.
    
    Output strictly as JSON:
    {{
        "company_name": "...",
        "role": "...",
        "eligibility_criteria": "...",
        "ctc": "...",
        "stipend": "...",
        "last_date": "...",
        "last_date_iso": "...",
        "location": "...",
        "process_details": "...",
        "is_eligible": true/false,
        "rejection_reason": "..."
    }}
    """
    
    gemini_contents = []
    for pdf_path in job_data['pdfs']:
        print(f"Uploading {pdf_path} to Gemini...")
        up_file = client.files.upload(file=pdf_path)
        gemini_contents.append(up_file)
        
    gemini_contents.append(prompt)
    
    response = client.models.generate_content(
        model='gemini-3.5-flash-lite',
        contents=gemini_contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
        )
    )
    try:
        return json.loads(response.text)
    except:
        return None

def main():
    profile = load_profile()
    conn = init_db()
    jobs_data = fetch_cdc_emails()
    if not jobs_data: return
    if isinstance(jobs_data, tuple): jobs, mail = jobs_data
    else: jobs, mail = jobs_data, None
    
    if not jobs and os.path.exists("/Users/apple/Downloads/Machaxi - Super Dream Internship: Placement - 2027 Batch.pdf"):
        # For testing if no emails
        print("Fallback test.")
        jobs.append({
            "subject": "Machaxi Placement",
            "sender": "cdc",
            "pdfs": ["/Users/apple/Downloads/Machaxi - Super Dream Internship: Placement - 2027 Batch.pdf"]
        })
        
    for job in jobs:
        print(f"Processing email: {job['subject']}")
        c = conn.cursor()
        c.execute("SELECT 1 FROM internships WHERE email_id = ?", (job['subject'],))
        if c.fetchone():
            print(f"Already in DB, skipping Gemini upload: {job['subject']}")
            if mail and 'eid' in job:
                mail.store(job['eid'], '+FLAGS', '\\Seen')
            continue
        result = check_eligibility_with_gemini(job, profile)
        if result:
            try:
                c.execute("""
                    INSERT INTO internships 
                    (company_name, eligibility_criteria, ctc, stipend, last_date, role, location, process_details, is_eligible, rejection_reason, email_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    result.get("company_name", "Unknown"),
                    result.get("eligibility_criteria", ""),
                    str(result.get("ctc", "")),
                    str(result.get("stipend", "")),
                    result.get("last_date", ""),
                    str(result.get("role", "")),
                    str(result.get("location", "")),
                    str(result.get("process_details", "")),
                    result.get("is_eligible", False),
                    result.get("rejection_reason", ""),
                    job['subject'] # Unique identifier
                ))
                conn.commit()
                generate_dashboard.generate()

                if mail and 'eid' in job:
                    mail.store(job['eid'], '+FLAGS', '\\Seen')
                    print(f"Marked {job['eid']} as seen.")

                
                if result.get("is_eligible"):
                    comp = result.get('company_name', 'Company')
                    os.system(f"""osascript -e 'display notification "You are eligible for {comp}! Check dashboard." with title "New Eligible Internship"' """)
                    
                    iso_date = result.get("last_date_iso")
                    if iso_date:
                        try:
                            if len(iso_date) > 19: iso_date = iso_date[:19]
                            dt = datetime.datetime.strptime(iso_date, "%Y-%m-%dT%H:%M:%S")
                            start_str = dt.strftime("%m/%d/%Y %I:%M:%S %p")
                            end_str = (dt + datetime.timedelta(hours=1)).strftime("%m/%d/%Y %I:%M:%S %p")
                            os.system(f'''osascript -e 'tell application "Calendar"
                                if (count of calendars) > 0 then
                                    tell calendar 1
                                        make new event with properties {{summary:"Deadline: {comp} Internship", start date:date "{start_str}", end date:date "{end_str}"}}
                                    end tell
                                end if
                            end tell' ''')
                        except: pass
            except Exception as e:
                print("DB Save error:", e)


    if mail:
        try:
            mail.close()
            mail.logout()
        except: pass

if __name__ == "__main__":
    main()
