# 🔐 MediScan AI - Admin Login Guide

## 🎯 Quick Start

### 1. Start Backend (if not running)
```powershell
# Option 1: Double-click this file
START_BACKEND.bat

# Option 2: Manual command
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run
```

### 2. Start Admin Dashboard (if not running)
```powershell
cd "d:\Medical Mobile APP\apps\web-admin"
npm run dev
```

### 3. Open Admin Panel
```
http://localhost:5173
```

---

## 🔐 Admin Login Credentials

- **Email:** `admin@mediscan.ai`
- **Password:** `Admin@1234`

*(Pre-filled in the login form)*

---

## ✅ What You'll See

### Login Page Features:
- ✅ **White card** in center with rounded corners
- ✅ **Gradient blue background**
- ✅ **Backend status badge** (Green = Connected, Red = Disconnected)
- ✅ **Pre-filled credentials**
- ✅ **Password show/hide toggle**
- ✅ **Professional error messages**

### After Login:
- ✅ Admin Dashboard
- ✅ User Management
- ✅ Scan History
- ✅ Statistics & Analytics

---

## 🔧 Troubleshooting

### Backend Disconnected Badge?

**Solution:** Start the backend
```powershell
cd "d:\Medical Mobile APP\backend\MediScan.API"
dotnet run
```

Wait for: `Now listening on: http://localhost:5000`

Then **refresh** the browser (Ctrl + Shift + R)

### Styling Not Loading?

**Solution:** Hard refresh the browser
- Press **Ctrl + Shift + R** (Chrome/Edge)
- Or **Ctrl + F5** (Firefox)
- Or clear browser cache

### Login Button Disabled?

**Reason:** Backend status is "disconnected"

**Solution:** Start backend first (see above)

---

## 📊 Database Information

**Location:** `d:\Medical Mobile APP\backend\MediScan.API\mediscan_dev.db`

**Type:** SQLite (file-based database)

**Auto-created:** Yes, on first backend run

**Pre-seeded Users:**
- Admin: admin@mediscan.ai / Admin@1234
- Doctor: doctor@mediscan.ai / Doctor@1234
- Patient: patient@mediscan.ai / Patient@1234

---

## 🚀 All Services

| Service | URL | Status |
|---------|-----|--------|
| **Backend API** | http://localhost:5000 | ✅ Required |
| **Admin Dashboard** | http://localhost:5173 | ✅ Required |
| **AI Server** | http://localhost:8000 | Optional |
| **Mobile App** | Expo QR (8081) | Optional |

---

## 🔍 Health Checks

### Backend Health
```powershell
curl http://localhost:5000/api/v1/health
```
**Expected:** `{"status":"Healthy","timestamp":"...","version":"1.0.0"}`

### Admin Dashboard
```
http://localhost:5173
```
**Expected:** Login page loads with green "Backend Connected" badge

---

## ✅ Fixed Issues

### 1. Port Configuration (Fixed)
- Backend now runs on port **5000** (was 5015)
- Matches all documentation and dashboard expectations

### 2. CORS Configuration (Fixed)
- Backend now allows requests from `localhost:5173`
- Admin dashboard can connect successfully
- Green badge shows "Backend Connected"

### 3. Database Path (Fixed)
- Correct database name: `mediscan_dev.db`
- Auto-creates on first run with admin user

---

## 📝 Notes

- **Login page styling is correct** with white card and rounded corners
- **If styling doesn't appear:** Hard refresh browser (Ctrl + Shift + R)
- **Backend must be running** for login to work
- **CORS is properly configured** for admin dashboard
- **Database is SQLite** - no separate server needed

---

## 🎉 Everything Working?

After starting both services and opening http://localhost:5173:

✅ Green badge: "Backend Connected"  
✅ White card with rounded corners in center  
✅ Gradient blue background  
✅ Pre-filled credentials  
✅ Sign In button enabled  

**Click "Sign In" and you're in!** 🚀

---

**For more details, see:**
- `BACKEND_SETUP.md` - Complete backend documentation
- `QUICK_START.md` - Running all services
- `AZURE_SETUP_GUIDE.md` - Azure deployment guide
