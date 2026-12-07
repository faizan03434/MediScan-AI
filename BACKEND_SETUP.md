# Backend Setup Guide — Database & Connection

## 🗄️ Database Configuration

### Current Setup:
- **Database:** SQLite (Development)
- **File:** `mediscan_dev.db` (auto-created)
- **Location:** `backend/MediScan.API/`
- **Provider:** Configured in `appsettings.json`

---

## 📂 Configuration File

**File:** `backend/MediScan.API/appsettings.json`

```json
{
  "ConnectionStrings": {
    "DefaultConnection": "Data Source=mediscan_dev.db"
  },
  "Database": {
    "Provider": "sqlite"
  }
}
```

---

## 🚀 How to Start Backend (3 Ways)

### Method 1: Double-Click Script ⭐ (Easiest)
```
Double-click: START_BACKEND.bat
```

### Method 2: Command Line
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run
```

### Method 3: Visual Studio / Rider
```
Open: MediScan.API.csproj
Press: F5 (Run)
```

---

## ✅ What Happens on First Run

### 1. Database Auto-Creation
```
✓ Creates mediscan_dev.db (SQLite file)
✓ Runs EF Core migrations (creates all tables)
✓ Seeds default data (admin user, roles)
```

### 2. Tables Created
```sql
Users               -- Login accounts
ScanRecords         -- Medical scans
MedicationRecords   -- Medications
PrescriptionRecords -- Prescriptions
AuditLogs          -- All actions logged
RefreshTokens      -- Active sessions
Roles              -- Admin, Doctor, User
AccountDeletionJobs -- Soft delete queue
```

### 3. Default Admin Created
```
Email: admin@mediscan.ai
Password: Admin@1234
Role: Admin
```

---

## 🔍 Check Backend Status

### 1. Health Check (Browser)
```
http://localhost:5000/api/v1/health
```

**Expected Response:**
```json
{
  "status": "Healthy"
}
```

### 2. Health Check (PowerShell)
```powershell
curl http://localhost:5000/api/v1/health
```

### 3. Check Database File
```powershell
# Check if database exists
Test-Path "d:\Medical Mobile APP\backend\MediScan.API\mediscan_dev.db"
```

---

## 🛠️ Troubleshooting

### ❌ "Backend Disconnected" Badge

**Reason 1: Backend Not Running**
```powershell
# Start backend
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run
```

**Reason 2: Port 5000 Already in Use**
```powershell
# Check what's using port 5000
netstat -ano | findstr :5000

# Kill process
taskkill /PID <PID> /F
```

**Reason 3: Database Error**
```powershell
# Check backend console for errors
# Look for:
# - "Database initialization failed"
# - "Unable to open database file"
```

---

### ❌ Database Not Created

**Solution 1: Manual Initialization**
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run --initialize-database
```

**Solution 2: Run Migrations**
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet ef database update
```

---

### ❌ "Login Failed" Error

**Reason 1: Backend Not Running**
```
Check: http://localhost:5000/api/v1/health
```

**Reason 2: Wrong Credentials**
```
Email: admin@mediscan.ai
Password: Admin@1234
(Case sensitive!)
```

**Reason 3: Admin Not Created**
```powershell
# Provision admin manually
cd "d:\Medical Mobile APP\backend\MediScan.API"

# Set environment variables
$env:MEDISCAN_BOOTSTRAP_ADMIN_EMAIL="admin@mediscan.ai"
$env:MEDISCAN_BOOTSTRAP_ADMIN_PASSWORD="Admin@1234"
$env:MEDISCAN_BOOTSTRAP_EMAIL_VERIFIED="true"

# Run provision
dotnet run --provision-admin
```

---

## 🔄 Database Providers

### SQLite (Current - Development) ✅
```json
{
  "Database": {
    "Provider": "sqlite"
  },
  "ConnectionStrings": {
    "DefaultConnection": "Data Source=mediscan_dev.db"
  }
}
```

**Pros:**
- ✅ No separate server needed
- ✅ File-based (easy to delete/reset)
- ✅ Perfect for development

**Cons:**
- ⚠️ Not recommended for production
- ⚠️ No concurrent writes
- ⚠️ Max ~1GB recommended

---

### PostgreSQL (Production)
```json
{
  "Database": {
    "Provider": "postgres"
  },
  "ConnectionStrings": {
    "DefaultConnection": "Host=localhost;Database=mediscan_prod;Username=postgres;Password=your_password"
  }
}
```

**Pros:**
- ✅ Production-ready
- ✅ Concurrent connections
- ✅ Full ACID compliance
- ✅ Azure PostgreSQL support

**Cons:**
- ⚠️ Requires PostgreSQL server installed
- ⚠️ More complex setup

---

## 📊 View Database Data

### Method 1: SQLite Viewer (VS Code Extension) ⭐
```
1. Install: "SQLite Viewer" extension in VS Code
2. Open: backend/MediScan.API/mediscan_dev.db
3. Right-click → "Open Database"
4. Browse tables in sidebar
```

### Method 2: DB Browser for SQLite
```
1. Download: https://sqlitebrowser.org/
2. Open: mediscan_dev.db
3. Browse Data tab
```

### Method 3: Admin Dashboard
```
http://localhost:5173
Login → View users, scans, audit logs
```

---

## 🔐 Connection String Explained

### SQLite
```
Data Source=mediscan_dev.db
```
- `Data Source` = Database file name
- Relative path (creates in API folder)

### PostgreSQL
```
Host=localhost;Database=mediscan_prod;Username=postgres;Password=secret;SSL Mode=Require
```
- `Host` = Server address (localhost or remote)
- `Database` = Database name
- `Username` = DB username
- `Password` = DB password
- `SSL Mode` = Encryption (require for production)

---

## 🧪 Testing Backend

### 1. Start Backend
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run
```

**Expected Output:**
```
info: Microsoft.Hosting.Lifetime[14]
      Now listening on: http://localhost:5000
Application started. Press Ctrl+C to shut down.
```

### 2. Test Health Endpoint
```powershell
curl http://localhost:5000/api/v1/health
```

**Expected:**
```json
{"status":"Healthy"}
```

### 3. Test Login
```powershell
curl -X POST http://localhost:5000/api/v1/auth/login `
  -H "Content-Type: application/json" `
  -d '{"email":"admin@mediscan.ai","password":"Admin@1234"}'
```

**Expected:**
```json
{
  "success": true,
  "data": {
    "accessToken": "eyJ...",
    "refreshToken": "...",
    "user": {
      "id": "...",
      "email": "admin@mediscan.ai",
      "role": "Admin"
    }
  }
}
```

---

## 📍 Backend URLs

| Endpoint | URL | Purpose |
|----------|-----|---------|
| Health Check | http://localhost:5000/api/v1/health | Server status |
| Login | http://localhost:5000/api/v1/auth/login | Admin login |
| Register | http://localhost:5000/api/v1/auth/register | New user |
| Admin Stats | http://localhost:5000/api/v1/admin/stats | Dashboard |
| Swagger | http://localhost:5000/swagger | API docs |

---

## 🔄 Reset Database

### Option 1: Delete File
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
Remove-Item mediscan_dev.db
dotnet run  # Creates fresh database
```

### Option 2: Reinitialize
```powershell
Remove-Item mediscan_dev.db
dotnet run --initialize-database
```

---

## 📦 Database Schema

### Users Table
```sql
CREATE TABLE Users (
    Id TEXT PRIMARY KEY,
    FullName TEXT NOT NULL,
    Email TEXT UNIQUE,
    PasswordHash TEXT,
    Role TEXT CHECK(Role IN ('Admin','Doctor','User')),
    IsActive INTEGER DEFAULT 1,
    EmailConfirmed INTEGER DEFAULT 0,
    SecurityStamp TEXT,
    CreatedAt TEXT,
    LastLogin TEXT
);
```

### ScanRecords Table
```sql
CREATE TABLE ScanRecords (
    Id TEXT PRIMARY KEY,
    UserId TEXT NOT NULL,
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

---

## ✅ Quick Checklist

Before running admin dashboard:

- [ ] Backend running: `dotnet run`
- [ ] Health check passes: `curl localhost:5000/api/v1/health`
- [ ] Database created: `mediscan_dev.db` exists
- [ ] Admin seeded: Check console for "Database seeding complete"
- [ ] Port 5000 free: `netstat -ano | findstr :5000`
- [ ] Admin dashboard: http://localhost:5173
- [ ] Login works: admin@mediscan.ai / Admin@1234

---

## 🎯 Summary

**Database:** SQLite (file-based, auto-created)  
**Location:** `backend/MediScan.API/mediscan_dev.db`  
**Start Backend:** `dotnet run` or double-click `START_BACKEND.bat`  
**Check Status:** http://localhost:5000/api/v1/health  
**Admin Login:** admin@mediscan.ai / Admin@1234  
**View Data:** VS Code SQLite Viewer or Admin Dashboard

---

**Backend disconnected fix:**
1. Start backend: `cd backend\MediScan.API && dotnet run`
2. Wait for "Now listening on: http://localhost:5000"
3. Refresh admin dashboard
4. Badge should turn green ✅
