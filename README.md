# Firm Daily Work Tracker

Simple web app for a CA firm to track every employee's daily work:
what was done today, what is pending, for which company, and by when.

- **Admin (Narayan)** sees all work, employee-wise pending, staff users,
  and CSV export.
- **Staff** see only their own work.
- **Companies**: name, GSTIN, PAN, TAN, contact, assigned employee.
  Each company page shows full work history, pending first.
- **Work entry**: date, employee, company (dropdown or type a new name),
  work type (GST, ITR, TDS, Audit, Accounting, ROC/MCA, Notice Reply,
  Registration, Other), work done today, pending work, due date,
  status (Pending / In Progress / Done / Waiting for Client; Overdue is
  automatic when the due date passes), remarks.
- **Notes (write details here)**: a large notes box on every entry.
  It is **compulsory when Work Type is "Other"**, so the admin can read
  exactly what that work was. Notes are shown prominently in the work
  list, dashboard and company history, are searchable, and are included
  in the CSV export.
- Mobile-friendly, big buttons, simple English.

## Run locally

```bash
cd firm-work-tracker-app
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python3 app.py
```

Open http://127.0.0.1:8001

First login: **admin / change-me-123**
Change the password at once (Staff Users page → Change My Password),
then add each staff member there with a username and password.

Data is saved in `work_tracker.db` (SQLite) in this folder.
Back up by copying that one file.

## Put it live for staff (like the bill tracker)

1. Create a free PostgreSQL database on **Neon** and copy its
   connection string.
2. Push this folder to a **GitHub** repository.
3. On **Render**, create a Web Service from that repo:
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app`
   - Environment variables:
     - `DATABASE_URL` = the Neon connection string
       (without this, Render's disk is wiped on restart and data is lost)
     - `SECRET_KEY` = any long random text
     - `ADMIN_PASSWORD` = a strong first password for admin
       (only used when the database is first created)
4. Open the Render URL, login as admin, change password, add staff,
   add companies. Staff login from their phones with the same URL.

Note: Render free tier sleeps when idle; first open can take ~50 seconds,
same as the bill tracker.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use sample data only, in a temporary database.
