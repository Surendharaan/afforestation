# GreenTrack | Smart Afforestation Management

A Flask and SQLite web application for registering planted trees and tracking their health, growth, inspections, and maintenance. No sensors or other hardware are required.

## Run locally

Python 3.9 or newer is recommended.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000. The SQLite database and photo upload directory are created automatically on first run.

## Demo accounts

- Admin: `admin` / `admin123`
- Volunteer: `volunteer` / `volunteer123`

The admin can register trees and upload a planting photo. Both roles can browse tree records, submit inspections with photos, and log maintenance. Reports download as CSV and can be opened in spreadsheet software.

## Included

- Dashboard totals and survival rate (healthy plus damaged trees divided by total planted)
- Tree register with search and condition filters
- Tree details, planting and inspection photo uploads with previews, growth updates, and inspection history
- Downloadable per-tree QR codes that open a public, read-only tree summary
- Automatic photo-based status estimates (green foliage and visible exposed wood cues)
- Watering and general maintenance activity log
- CSV progress report
- Leaflet map for trees with coordinates and Chart.js planting activity chart
- CSRF-protected forms, password hashing, role checks, and upload size/type restrictions

Photo status is a basic image heuristic, not a diagnosis: lighting, season, background, and camera framing can cause errors. Verify estimates in the field. QR scan pages expose the tree's tag, species, condition, location, height, and planting photo to anyone with the QR link.

The app listens on the local network for QR scanning. To use QR codes from a phone, keep the phone and computer on the same Wi-Fi and allow Python through the local firewall. Set `GREENTRACK_PUBLIC_URL` if the detected address is not reachable, for example `http://192.168.1.25:5000`. The map tiles, fonts, Leaflet, and Chart.js are loaded from external services and require an internet connection. Set a strong `SECRET_KEY` environment variable before deploying beyond a local demonstration. Change the demo passwords for any shared deployment.