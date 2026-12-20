# MediScan AI — Quick Start Guide

**Run everything locally in 5 minutes!**

---

## 🚀 Quick Commands

```bash
# Terminal 1: Backend API
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run

# Terminal 2: AI Server
cd "d:\Medical Mobile APP\ai-server"
.\.venv\Scripts\Activate.ps1
python main.py

# Terminal 3: Admin Dashboard
cd "d:\Medical Mobile APP\apps\web-admin"
npm run dev

# Terminal 4: Mobile App
cd "d:\Medical Mobile APP\apps\mobile"
npx expo start
```

**Data Location:** `backend\MediScan.API\mediscan.db` (SQLite file)

---

## 📂 Data Storage Locations

### Database (SQLite - Development)
```
d:\Medical Mobile APP\backend\MediScan.API\mediscan.db
```
**Contains:**
- Users (login accounts)
- Scan records (medical scans)
- Medication records
- Audit logs
- Prescription records

**View Database:**
```bash
# Install DB Browser for SQLite (optional)
# Or use VS Code extension: SQLite Viewer
```

### Image Storage (Local - Development)
```
d:\Medical Mobile APP\storage\
├── scans\{userId}\           # Medical scan images
└── prescriptions\{userId}\   # Prescription photos
```

### AI Models
```
d:\Medical Mobile APP\ai-server\models\
├── research\                 # Trained models (24+)
│   ├── retina-fundus-pilot-v1\
│   ├── skin-cnn-v2\
│   └── ...
└── pretrained\               # ImageNet backbones
```

### Logs
```
d:\Medical Mobile APP\backend\MediScan.API\logs\      # Backend logs
d:\Medical Mobile APP\ai-server\logs\                 # AI server logs
```

---

## 🎯 Step 1: Backend API

```powershell
# Navigate to backend
cd "d:\Medical Mobile APP\backend\MediScan.API"

# Run API server
dotnet run
```

**Output:**
```
info: Microsoft.Hosting.Lifetime[14]
      Now listening on: http://localhost:5000
✅ Backend running on http://localhost:5000
```

**Test API:**
```bash
# Health check
curl http://localhost:5000/api/v1/health

# Should return: {"status":"Healthy"}
```

**Admin Login (Default Development Seed):**
- Email: `admin@mediscan.ai` (seeded in `Development` only)
- Password: See `LOGIN_GUIDE.md` or provision explicitly via `MEDISCAN_BOOTSTRAP_ADMIN_*`

---

## 🤖 Step 2: AI Server

```powershell
# Navigate to AI server
cd "d:\Medical Mobile APP\ai-server"

# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Run FastAPI server
python main.py
```

**Output:**
```
INFO:     Uvicorn running on http://0.0.0.0:8000
✅ AI Server running on http://localhost:8000
```

**Test AI Server:**
```bash
# Liveness probe (unauthenticated)
curl http://localhost:8000/health/live

# Detailed GPU/health check (requires internal API key)
curl -H "Authorization: Bearer internal-dev-key" http://localhost:8000/health

# API docs (Swagger — only enabled when AI_ENVIRONMENT=development and AI_DEBUG=true)
# Open in browser: http://localhost:8000/docs
```

---

## 💻 Step 3: Admin Dashboard

```powershell
# Navigate to admin dashboard
cd "d:\Medical Mobile APP\apps\web-admin"

# Start dev server
npm run dev
```

**Output:**
```
  VITE v6.0.0  ready in 500 ms

  ➜  Local:   http://localhost:5173/
✅ Admin Dashboard running on http://localhost:5173
```

**Access Dashboard:**
1. Open browser: `http://localhost:5173`
2. Login with admin credentials
3. View dashboard, users, scans, audit logs

---

## 📱 Step 4: Mobile App

```powershell
# Navigate to mobile app
cd "d:\Medical Mobile APP\apps\mobile"

# Start Expo
npx expo start
```

**Output:**
```
› Metro waiting on exp://192.168.1.100:8081
› Scan the QR code above with Expo Go (Android) or Camera (iOS)
✅ Mobile App running
```

**Test on Phone:**
1. Install **Expo Go** app (Android/iOS)
2. Scan QR code from terminal
3. App will open on your phone

**Test on Simulator:**
```bash
# Android emulator
npx expo start --android

# iOS simulator (Mac only)
npx expo start --ios
```

---

## 🔍 Viewing Data

### Method 1: Admin Dashboard (Easiest)
```
http://localhost:5173
Login → View users, scans, audit logs
```

### Method 2: SQLite Database (Direct)

**Using VS Code Extension:**
1. Install: "SQLite Viewer" extension
2. Open: `backend\MediScan.API\mediscan.db`
3. Right-click → "Open Database"

**Using DB Browser:**
1. Download: https://sqlitebrowser.org/
2. Open: `backend\MediScan.API\mediscan.db`
3. Browse Data tab

**Tables:**
- `Users` — User accounts
- `ScanRecords` — Medical scans
- `MedicationRecords` — Medications
- `PrescriptionRecords` — Prescriptions
- `AuditLogs` — All actions logged
- `RefreshTokens` — Active sessions

### Method 3: API Endpoints

**Get all users (Admin only):**
```bash
# 1. Login as admin
curl -X POST http://localhost:5000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@mediscan.ai","password":"your_password"}'

# 2. Get token from response
# 3. Use token to access admin endpoints
curl http://localhost:5000/api/v1/admin/users \
  -H "Authorization: Bearer YOUR_TOKEN_HERE"
```

---

## 🧪 Testing the System

### Create Test User (Backend)
```bash
curl -X POST http://localhost:5000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{
    "fullName": "Test User",
    "email": "test@example.com",
    "password": "Test123!@#",
    "role": "User"
  }'
```

### Upload Test Scan (Mobile App)
1. Open mobile app
2. Login with test user
3. Go to "New Scan"
4. Take photo or upload from gallery
5. Select scan type (e.g., Skin Disease)
6. Submit
7. View result

### View Data
- **Admin Dashboard:** http://localhost:5173/scans
- **Database:** `SELECT * FROM ScanRecords;`
- **Storage:** Check `storage\scans\{userId}\`

---

## 🛠️ Troubleshooting

### Backend not starting?
```bash
# Check port 5000 is free
netstat -ano | findstr :5000

# If occupied, change port in launchSettings.json
# Or kill process: taskkill /PID <PID> /F
```

### AI Server errors?
```bash
# Reinstall dependencies
pip install -r requirements.txt

# Check Python version
python --version  # Should be 3.11+
```

### Mobile app not connecting?
```bash
# Check API URL in mobile app config
# File: apps/mobile/app.config.js
# Should point to your local IP (not localhost)
```

### Database locked?
```bash
# Close all SQLite connections
# Restart backend
dotnet run
```

---

## 📊 Database Schema (Quick Reference)

### Users Table
```sql
CREATE TABLE Users (
    Id TEXT PRIMARY KEY,
    FullName TEXT NOT NULL,
    Email TEXT UNIQUE,
    PasswordHash TEXT,
    Role TEXT,  -- 'Admin', 'Doctor', 'User'
    IsActive INTEGER DEFAULT 1,
    CreatedAt TEXT
);
```

### ScanRecords Table
```sql
CREATE TABLE ScanRecords (
    Id TEXT PRIMARY KEY,
    UserId TEXT,
    ScanType TEXT,  -- 'Anemia', 'SkinDisease', etc.
    Status TEXT,    -- 'Pending', 'Completed', 'Failed'
    DetectionResult TEXT,
    ConfidenceScore REAL,
    ImageUrl TEXT,
    ImageBlobName TEXT,
    CreatedAt TEXT,
    CompletedAt TEXT,
    FOREIGN KEY (UserId) REFERENCES Users(Id)
);
```

### AuditLogs Table
```sql
CREATE TABLE AuditLogs (
    Id INTEGER PRIMARY KEY AUTOINCREMENT,
    Timestamp TEXT,
    Action TEXT,
    EntityType TEXT,
    EntityId TEXT,
    UserId TEXT,
    OldValues TEXT,
    NewValues TEXT,
    IpAddress TEXT
);
```

---

## 🔄 Data Flow

1. **User registers** → `Users` table
2. **User logs in** → JWT token created → `RefreshTokens` table
3. **User uploads scan** → Image saved to `storage/` → `ScanRecords` table
4. **AI processes scan** → Sends to AI server (port 8000)
5. **Result returned** → Updates `ScanRecords` table (DetectionResult, ConfidenceScore)
6. **Admin views** → Queries database via `/api/v1/admin/scans`
7. **All actions logged** → `AuditLogs` table

---

## 📍 URLs Summary

| Service | URL | Port |
|---------|-----|------|
| **Backend API** | http://localhost:5000 | 5000 |
| **AI Server** | http://127.0.0.1:8000 | 8000 |
| **Admin Dashboard** | http://localhost:5173 | 5173 |
| **Mobile App** | Expo Go app | 8081 |
| **AI Docs (dev+debug only)** | http://127.0.0.1:8000/docs | 8000 |

---

## 🎯 Quick Test Checklist

- [ ] Backend API health check: `curl http://localhost:5000/api/v1/health`
- [ ] AI Server liveness check: `curl http://127.0.0.1:8000/health/live`
- [ ] Admin Dashboard loads: Open `http://localhost:5173`
- [ ] Mobile app loads: Scan QR code with Expo Go
- [ ] Database exists: Check `backend\MediScan.API\mediscan.db`
- [ ] Admin login works: Use auto-created admin account
- [ ] Create test user: Register via API or mobile app
- [ ] Upload test scan: Use mobile app camera
- [ ] View scan in admin: Check admin dashboard
- [ ] Check database: View `ScanRecords` table

---

## 🚀 All Services Running

```
✅ Backend API:       http://localhost:5000  (Terminal 1)
✅ AI Server:         http://localhost:8000  (Terminal 2)
✅ Admin Dashboard:   http://localhost:5173  (Terminal 3)
✅ Mobile App:        Expo Go QR code        (Terminal 4)

📂 Data stored in:    backend\MediScan.API\mediscan.db
📂 Images stored in:  storage\scans\{userId}\
```

---

**Everything running? Start testing! 🎉**

**Default Admin:**
- Check console output for auto-generated password
- Or reset in database: Update Users table

**Need help?** Check logs in `backend\MediScan.API\logs\`
