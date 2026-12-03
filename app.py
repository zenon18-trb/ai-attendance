import os
import io
import csv
import json
import time
import base64
import shutil
import tempfile
import asyncio
import uuid
from datetime import datetime, date, timedelta
from typing import List, Optional, Dict, Any

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ConfigDict
from PIL import Image
import numpy as np
import jwt
from jwt import PyJWKClient
from supabase_repo import get_organization_settings, save_organization_settings, download_face_image, list_all_attendance, ensure_organization, list_people as supabase_list_people, create_person as supabase_create_person, delete_person as supabase_delete_person, list_attendance as supabase_list_attendance, create_attendance as supabase_create_attendance, delete_attendance as supabase_delete_attendance, upload_face_image, create_signed_image_url, SupabaseRepositoryError

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
LOCAL_DEMO_MODE = os.environ.get("LOCAL_DEMO_MODE", "false").lower() == "true"
SUPABASE_JWT_SECRET = os.environ.get("SUPABASE_JWT_SECRET", "")
SUPABASE_JWKS_URL = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json" if SUPABASE_URL else ""
_jwks_client = PyJWKClient(SUPABASE_JWKS_URL) if SUPABASE_JWKS_URL else None

PUBLIC_API_PATHS = {"/api/supabase-config", "/health"}

def verify_access_token(token: str) -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg")
        if algorithm == "HS256" and SUPABASE_JWT_SECRET:
            return jwt.decode(token, SUPABASE_JWT_SECRET, algorithms=["HS256"], audience="authenticated")
        if algorithm in {"RS256", "ES256"} and _jwks_client:
            signing_key = _jwks_client.get_signing_key_from_jwt(token)
            return jwt.decode(token, signing_key.key, algorithms=[algorithm], audience="authenticated")
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid authentication token") from exc
    raise HTTPException(status_code=401, detail="Authentication is not configured")

async def require_authenticated_request(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.url.path not in PUBLIC_API_PATHS:
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            return JSONResponse(status_code=401, content={"detail": "Authentication required"})
        try:
            request.state.user = verify_access_token(authorization[7:].strip())
            user_id = request.state.user.get("sub")
            if not user_id:
                return JSONResponse(status_code=401, content={"detail": "Invalid authentication token"})
            try:
                request.state.organization_id = ensure_organization(user_id)
            except SupabaseRepositoryError:
                return JSONResponse(status_code=503, content={"detail": "Organization service unavailable"})
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    content_length = request.headers.get("content-length", "0")
    if not content_length.isdigit():
        return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})
    if int(content_length) > 12 * 1024 * 1024:
        return JSONResponse(status_code=413, content={"detail": "Request payload is too large"})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
    return response

# Initialize FastAPI App
app = FastAPI(
    title="AI Face Recognition Attendance System",
    description="Enterprise-grade AI Face Recognition & Attendance Monitoring Platform",
    version="2.0.0"
)

# Restrict cross-origin access; same-origin deployment remains the default.
allowed_origins = [origin.strip() for origin in os.environ.get("ALLOWED_ORIGINS", "").split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
app.middleware("http")(require_authenticated_request)

@app.exception_handler(SupabaseRepositoryError)
async def repository_error_handler(request: Request, exc: SupabaseRepositoryError):
    return JSONResponse(status_code=503, content={"detail": "Storage service unavailable. Please try again."})

# Base Paths (Source Repo)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# Helper to check if a directory is writable
def is_directory_writable(path: str) -> bool:
    if not os.path.exists(path):
        try:
            os.makedirs(path, exist_ok=True)
        except Exception:
            return False
    try:
        test_file = os.path.join(path, f".write_test_{int(time.time()*1000)}")
        with open(test_file, "w") as f:
            f.write("test")
        if os.path.exists(test_file):
            os.remove(test_file)
        return True
    except Exception:
        return False

# Determine Storage Directory (Support serverless / read-only Vercel / AWS Lambda environments)
is_serverless = bool(
    os.environ.get("VERCEL")
    or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    or os.environ.get("LAMBDA_TASK_ROOT")
)

default_data_dir = os.path.join(BASE_DIR, "data")
if is_serverless or not is_directory_writable(default_data_dir):
    STORAGE_ROOT = os.path.join(tempfile.gettempdir(), "ai_attendance_storage")
else:
    STORAGE_ROOT = BASE_DIR

IMAGES_DIR = os.path.join(STORAGE_ROOT, "Images")
DATA_DIR = os.path.join(STORAGE_ROOT, "data")
SNAPSHOTS_DIR = os.path.join(DATA_DIR, "snapshots")
ATTENDANCE_CSV = os.path.join(STORAGE_ROOT, "Attendence.csv")
ATTENDANCE_JSON = os.path.join(DATA_DIR, "attendance_logs.json")
PERSONS_JSON = os.path.join(DATA_DIR, "persons.json")
SETTINGS_JSON = os.path.join(DATA_DIR, "settings.json")
CASCADE_PATH = os.path.join(DATA_DIR, "haarcascade_frontalface_default.xml")

# Initialize and clone initial seed assets from repository to storage root if needed
try:
    os.makedirs(IMAGES_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
    
    if STORAGE_ROOT != BASE_DIR:
        seed_data_dir = os.path.join(BASE_DIR, "data")
        seed_images_dir = os.path.join(BASE_DIR, "Images")
        seed_csv = os.path.join(BASE_DIR, "Attendence.csv")
        
        # Copy persons.json
        seed_persons = os.path.join(seed_data_dir, "persons.json")
        if os.path.exists(seed_persons) and not os.path.exists(PERSONS_JSON):
            try:
                shutil.copy2(seed_persons, PERSONS_JSON)
            except Exception:
                pass
            
        # Copy settings.json
        seed_settings = os.path.join(seed_data_dir, "settings.json")
        if os.path.exists(seed_settings) and not os.path.exists(SETTINGS_JSON):
            try:
                shutil.copy2(seed_settings, SETTINGS_JSON)
            except Exception:
                pass

        # Copy attendance_logs.json
        seed_attendance = os.path.join(seed_data_dir, "attendance_logs.json")
        if os.path.exists(seed_attendance) and not os.path.exists(ATTENDANCE_JSON):
            try:
                shutil.copy2(seed_attendance, ATTENDANCE_JSON)
            except Exception:
                pass

        # Copy cascade xml
        seed_cascade = os.path.join(seed_data_dir, "haarcascade_frontalface_default.xml")
        if os.path.exists(seed_cascade) and not os.path.exists(CASCADE_PATH):
            try:
                shutil.copy2(seed_cascade, CASCADE_PATH)
            except Exception:
                pass

        # Copy CSV
        if os.path.exists(seed_csv) and not os.path.exists(ATTENDANCE_CSV):
            try:
                shutil.copy2(seed_csv, ATTENDANCE_CSV)
            except Exception:
                pass

        # Copy seed images
        if os.path.exists(seed_images_dir):
            for img_f in os.listdir(seed_images_dir):
                s_path = os.path.join(seed_images_dir, img_f)
                d_path = os.path.join(IMAGES_DIR, img_f)
                if os.path.isfile(s_path) and not os.path.exists(d_path):
                    try:
                        shutil.copy2(s_path, d_path)
                    except Exception:
                        pass
except Exception as e:
    print(f"Storage init notice: {e}")

# Default Settings
DEFAULT_SETTINGS = {
    "office_start_time": "09:00",
    "late_grace_minutes": 15,
    "cooldown_seconds": 300,  # 5 minutes anti-duplicate check-in cooldown
    "confidence_threshold": 0.55,
    "sound_effects_enabled": True,
    "speech_announcement_enabled": True,
    "organization_name": "AI Attendance System",
    "theme_mode": "dark"
}

# In-Memory Cache & State (guarantees zero-500s even if disk is restricted)
_in_memory_settings: Dict[str, Any] = DEFAULT_SETTINGS.copy()
_in_memory_persons: List[Dict[str, Any]] = []
_in_memory_records: List[Dict[str, Any]] = []
connected_websockets: List[WebSocket] = []
known_face_names: List[str] = []
last_mark_timestamps: Dict[str, float] = {}

# ----------------- Helper Functions ----------------- #

def load_settings() -> Dict[str, Any]:
    global _in_memory_settings
    if os.path.exists(SETTINGS_JSON):
        try:
            with open(SETTINGS_JSON, "r", encoding="utf-8") as f:
                saved = json.load(f)
                _in_memory_settings = {**DEFAULT_SETTINGS, **saved}
                return _in_memory_settings
        except Exception:
            pass
    return _in_memory_settings.copy()

def save_settings(settings: Dict[str, Any]):
    global _in_memory_settings
    _in_memory_settings = {**DEFAULT_SETTINGS, **settings}
    try:
        with open(SETTINGS_JSON, "w", encoding="utf-8") as f:
            json.dump(_in_memory_settings, f, indent=2)
    except Exception as e:
        print(f"Disk save settings warning: {e}")

def load_persons() -> List[Dict[str, Any]]:
    global _in_memory_persons
    if not LOCAL_DEMO_MODE:
        return list(_in_memory_persons)
    persons_map = {}
    
    # 1. From file if exists
    if os.path.exists(PERSONS_JSON):
        try:
            with open(PERSONS_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
                for p in data:
                    persons_map[p["name"].upper()] = p
        except Exception:
            pass
    elif _in_memory_persons:
        for p in _in_memory_persons:
            persons_map[p["name"].upper()] = p

    # 2. Check seed persons if map is empty
    if not persons_map:
        seed_persons = os.path.join(BASE_DIR, "data", "persons.json")
        if os.path.exists(seed_persons):
            try:
                with open(seed_persons, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for p in data:
                        persons_map[p["name"].upper()] = p
            except Exception:
                pass

    # 3. Synchronize with Images directory
    new_found = False
    for check_dir in [IMAGES_DIR, os.path.join(BASE_DIR, "Images")]:
        if os.path.exists(check_dir):
            for fname in os.listdir(check_dir):
                name, ext = os.path.splitext(fname)
                if ext.lower() in [".jpg", ".jpeg", ".png", ".webp"]:
                    uname = name.upper()
                    if uname not in persons_map:
                        persons_map[uname] = {
                            "id": f"EMP-{len(persons_map) + 1:04d}",
                            "name": uname,
                            "displayName": name.replace("_", " ").title(),
                            "department": "Engineering",
                            "role": "Team Member",
                            "email": f"{name.lower().replace(' ', '.')}@company.ai",
                            "image": f"/api/persons/photo/{fname}",
                            "registeredDate": datetime.now().strftime("%Y-%m-%d"),
                            "active": True
                        }
                        new_found = True
    
    persons_list = list(persons_map.values())
    _in_memory_persons = persons_list
    
    # Only write back if new persons were discovered
    if new_found:
        try:
            with open(PERSONS_JSON, "w", encoding="utf-8") as f:
                json.dump(persons_list, f, indent=2)
        except Exception as e:
            print(f"Disk save persons warning: {e}")
    
    return persons_list

def save_persons_list(persons: List[Dict[str, Any]]):
    global _in_memory_persons
    _in_memory_persons = persons
    try:
        with open(PERSONS_JSON, "w", encoding="utf-8") as f:
            json.dump(persons, f, indent=2)
    except Exception as e:
        print(f"Disk save persons warning: {e}")

def load_attendance_records() -> List[Dict[str, Any]]:
    global _in_memory_records
    if not LOCAL_DEMO_MODE:
        return list(_in_memory_records)
    records = []
    
    # 1. From file
    if os.path.exists(ATTENDANCE_JSON):
        try:
            with open(ATTENDANCE_JSON, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []
    elif _in_memory_records:
        records = list(_in_memory_records)

    # 2. Check seed attendance if empty
    if not records:
        seed_att = os.path.join(BASE_DIR, "data", "attendance_logs.json")
        if os.path.exists(seed_att):
            try:
                with open(seed_att, "r", encoding="utf-8") as f:
                    records = json.load(f)
            except Exception:
                pass

    # 3. Check CSV files (storage & seed, supporting both Attendence and Attendance spellings)
    csv_candidates = [
        ATTENDANCE_CSV,
        os.path.join(STORAGE_ROOT, "Attendance.csv"),
        os.path.join(BASE_DIR, "Attendence.csv"),
        os.path.join(BASE_DIR, "Attendance.csv")
    ]
    existing_keys = {f"{r.get('name', '').upper()}_{r.get('date', '')}_{r.get('time', '')}" for r in records}
    
    for c_path in csv_candidates:
        if os.path.exists(c_path):
            try:
                with open(c_path, "r", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    persons = {p["name"].upper(): p for p in load_persons()}
                    
                    for row in reader:
                        if not row or row[0].startswith("#") or len(row) < 3:
                            continue
                        name = row[0].strip().upper()
                        t_str = row[1].strip()
                        d_str = row[2].strip()
                        key = f"{name}_{d_str}_{t_str}"
                        
                        if key not in existing_keys:
                            p_info = persons.get(name, {})
                            status = "On Time"
                            try:
                                t_obj = datetime.strptime(t_str, "%H:%M:%S").time()
                                settings = load_settings()
                                start_t = datetime.strptime(settings.get("office_start_time", "09:00"), "%H:%M").time()
                                grace_min = settings.get("late_grace_minutes", 15)
                                late_limit = (datetime.combine(date.today(), start_t) + timedelta(minutes=grace_min)).time()
                                if t_obj > late_limit:
                                    status = "Late"
                            except Exception:
                                status = "Present"
                                
                            records.append({
                                "id": f"ATT-{int(time.time() * 1000)}-{len(records)}",
                                "name": name,
                                "displayName": p_info.get("displayName", name.replace("_", " ").title()),
                                "department": p_info.get("department", "General"),
                                "role": p_info.get("role", "Member"),
                                "time": t_str,
                                "date": d_str,
                                "status": status,
                                "confidence": 98.5,
                                "method": "AI Facial Recognition",
                                "snapshot": p_info.get("image", ""),
                                "timestamp": int(time.time() * 1000)
                            })
                            existing_keys.add(key)
            except Exception as e:
                print(f"Error reading CSV: {e}")

    records.sort(key=lambda x: (x.get("date", ""), x.get("time", "")), reverse=True)
    _in_memory_records = records
    return records

def save_attendance_records(records: List[Dict[str, Any]]):
    global _in_memory_records
    _in_memory_records = records
    try:
        with open(ATTENDANCE_JSON, "w", encoding="utf-8") as f:
            json.dump(records, f, indent=2)
    except Exception as e:
        print(f"Disk save attendance warning: {e}")

def append_to_csv(name: str, t_str: str, d_str: str):
    try:
        file_exists = os.path.exists(ATTENDANCE_CSV)
        has_content = file_exists and os.path.getsize(ATTENDANCE_CSV) > 0
        needs_newline = False
        if has_content:
            with open(ATTENDANCE_CSV, "rb") as f:
                f.seek(-1, os.SEEK_END)
                last_char = f.read(1)
                if last_char != b"\n":
                    needs_newline = True

        with open(ATTENDANCE_CSV, "a+", encoding="utf-8") as f:
            if not has_content:
                f.write("# Name,Time,Date\n")
            elif needs_newline:
                f.write("\n")
            f.write(f"{name},{t_str},{d_str}\n")
    except Exception as e:
        print(f"Disk append CSV warning: {e}")

# WebSocket Live Broadcast Helper
async def broadcast_event(event_type: str, data: Any):
    # Clients refresh through organization-scoped authenticated HTTP requests.
    return

# Models
class MarkAttendanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    confidence: Optional[float] = Field(default=96.0, ge=0, le=100)
    method: Optional[str] = Field(default="AI Facial Recognition", max_length=80)
    snapshot: Optional[str] = Field(default=None, max_length=8_000_000)
    deviceInfo: Optional[str] = Field(default="Front Door AI Kiosk", max_length=160)

class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    office_start_time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    late_grace_minutes: int = Field(ge=0, le=240)
    cooldown_seconds: int = Field(ge=0, le=86400)
    confidence_threshold: float = Field(ge=0, le=1)
    sound_effects_enabled: bool
    speech_announcement_enabled: bool
    organization_name: str = Field(min_length=1, max_length=120)
    theme_mode: Optional[str] = Field(default="dark", max_length=20)

class PersonCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    displayName: Optional[str] = Field(default=None, max_length=120)
    department: Optional[str] = Field(default="Engineering", max_length=120)
    role: Optional[str] = Field(default="Team Member", max_length=120)
    email: Optional[str] = Field(default=None, max_length=254)
    imageBase64: Optional[str] = Field(default=None, max_length=8_000_000)

class FrameRecognizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    frameBase64: str = Field(min_length=20, max_length=8_000_000)

# ----------------- AI Vision & Recognition Engines ----------------- #
CASCADE_PATH = os.path.join(DATA_DIR, "haarcascade_frontalface_default.xml")
face_cascade = None
HAS_CV2 = False
HAS_FACE_RECOGNITION = False

try:
    import face_recognition
    HAS_FACE_RECOGNITION = True
except Exception as e:
    print(f"Notice: face_recognition unavailable ({e}). Use manual check-in until the optional recognition dependency is installed.")

try:
    import cv2
    import numpy as np
    HAS_CV2 = True
    for c_path in [CASCADE_PATH, os.path.join(BASE_DIR, "data", "haarcascade_frontalface_default.xml")]:
        if os.path.exists(c_path):
            try:
                face_cascade = cv2.CascadeClassifier(c_path)
                break
            except Exception:
                pass
except Exception as e:
    print(f"Notice: OpenCV / NumPy unavailable in this environment ({e}). Manual check-in remains available.")
    HAS_CV2 = False

# Lightweight ONNX face engine (works on Vercel / serverless; no dlib needed)
HAS_FACE_ENGINE = False
try:
    import face_engine
    HAS_FACE_ENGINE = face_engine.engine_available()
    if not HAS_FACE_ENGINE:
        print("Notice: ONNX face engine models or onnxruntime missing; check ./models and requirements.txt.")
except Exception as e:
    print(f"Notice: ONNX face engine unavailable ({e}).")

FACE_MIN_SIMILARITY = float(os.environ.get("FACE_MIN_SIMILARITY", "0.40"))
_engine_embedding_cache: Dict[str, Any] = {}  # image_path -> embedding (kept while the function instance is warm)

# High-Performance In-Memory 128D Face Encodings Cache (Name -> np.ndarray)
known_face_encodings_cache: Dict[str, Any] = {}

def compute_face_encoding_from_file(img_path: str) -> Optional[Any]:
    """Safely compute 128-d face embedding from an image file on disk."""
    if not HAS_FACE_RECOGNITION or not os.path.exists(img_path):
        return None
    try:
        loaded_img = face_recognition.load_image_file(img_path)
        encs = face_recognition.face_encodings(loaded_img)
        if encs:
            return encs[0]
    except Exception as e:
        print(f"Encoding compute error on {img_path}: {e}")
    return None

def reload_face_encodings_cache():
    """Precompute and cache 128D face encodings for all enrolled staff."""
    global known_face_encodings_cache
    if not HAS_FACE_RECOGNITION:
        return
    cache = {}
    search_dirs = [IMAGES_DIR, os.path.join(BASE_DIR, "Images")]
    for d in search_dirs:
        if not os.path.exists(d):
            continue
        for fname in os.listdir(d):
            name, ext = os.path.splitext(fname)
            if ext.lower() in [".jpg", ".jpeg", ".png", ".webp"]:
                uname = name.upper()
                if uname not in cache:
                    fpath = os.path.join(d, fname)
                    enc = compute_face_encoding_from_file(fpath)
                    if enc is not None:
                        cache[uname] = enc
    known_face_encodings_cache = cache
    print(f"AI Face Recognition Engine: Cached {len(known_face_encodings_cache)} staff facial embeddings.")

# Warm-up encoding cache on startup
try:
    reload_face_encodings_cache()
except Exception as e:
    print(f"Encoding cache warmup notice: {e}")

# ----------------- REST API Endpoints ----------------- #

@app.get("/api/supabase-config")
async def supabase_config():
    """Expose only the public Supabase client configuration to the browser."""
    url = os.environ.get("SUPABASE_URL", "")
    publishable_key = os.environ.get("SUPABASE_PUBLISHABLE_KEY") or os.environ.get("SUPABASE_ANON_KEY", "")
    return {"url": url, "publishableKey": publishable_key}

@app.get("/health")
async def health_check():
    """System Diagnostic and Production Health Check Endpoint"""
    engine_name = "onnx (SCRFD + ArcFace MobileFaceNet)" if HAS_FACE_ENGINE else ("face_recognition (dlib 128D ResNet)" if HAS_FACE_RECOGNITION else ("opencv-vision" if HAS_CV2 else "resilient-fallback"))
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "engine": engine_name,
        "deepFaceRecognitionAvailable": HAS_FACE_ENGINE or HAS_FACE_RECOGNITION,
        "openCVAvailable": HAS_CV2,
        "cachedFaceEmbeddings": len(known_face_encodings_cache),
        "totalEnrolledStaff": len(load_persons()),
        "version": "2.0.0"
    }

@app.get("/api/status")
async def get_system_status(request: Request):
    people_rows = supabase_list_people(request.state.organization_id)
    attendance_rows = list_all_attendance(request.state.organization_id)
    persons = people_rows
    records = attendance_rows
    today_str = datetime.now().date().isoformat()
    today_records = [r for r in records if r.get("captured_at", "").startswith(today_str)]
    unique_present_today = len({r["person_name"].upper() for r in today_records})
    
    return {
        "status": "online",
        "systemTime": datetime.now().isoformat(),
        "totalRegistered": len(persons),
        "presentToday": unique_present_today,
        "totalLogsToday": len(today_records),
        "version": "2.0.0"
    }

def attendance_records(organization_id: str):
    people = {p["name"].upper(): p for p in supabase_list_people(organization_id)}
    records = []
    for row in list_all_attendance(organization_id):
        person = people.get(row["person_name"].upper(), {})
        records.append({
            "id": row["id"], "name": row["person_name"], "displayName": row["person_name"],
            "department": person.get("department") or "General", "role": person.get("role") or "Member",
            "date": row.get("captured_at", "")[:10], "time": row.get("captured_at", "")[11:19],
            "status": "On Time" if row.get("status") == "Present" else row.get("status", "On Time"),
            "confidence": round(float(row.get("confidence") or 0) * 100, 1),
            "snapshot": "", "method": row.get("method") or "Attendance check-in",
        })
    return records

@app.get("/api/attendance")
async def get_attendance(
    request: Request,
    search: Optional[str] = None,
    date_filter: Optional[str] = None,
    department: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0)
):
    records = attendance_records(request.state.organization_id)
    filtered = records

    if search:
        s = search.lower()
        filtered = [r for r in filtered if s in r.get("name", "").lower() or s in r.get("displayName", "").lower()]

    if date_filter:
        filtered = [r for r in filtered if r.get("date") == date_filter]

    if department and department != "All":
        filtered = [r for r in filtered if r.get("department", "").lower() == department.lower()]

    if status and status != "All":
        filtered = [r for r in filtered if r.get("status", "").lower() == status.lower()]

    total = len(filtered)
    paged = filtered[offset: offset + limit]

    return {
        "total": total,
        "records": paged,
        "limit": limit,
        "offset": offset
    }

@app.post("/api/attendance/mark")
async def mark_attendance(req: MarkAttendanceRequest, request: Request):
    settings = {**DEFAULT_SETTINGS, **get_organization_settings(request.state.organization_id)}
    people = supabase_list_people(request.state.organization_id)
    name_upper = req.name.strip().upper()
    p_info = next((p for p in people if p["name"].upper() == name_upper), None)
    if p_info is None:
        raise HTTPException(status_code=404, detail="Person is not in this organization")
    now = datetime.now()
    t_str = now.strftime("%H:%M:%S")
    d_str = now.strftime("%d/%m/%Y")
    now_ts = time.time()

    # Check anti-duplicate cooldown
    cooldown = settings.get("cooldown_seconds", 300)
    last_time = last_mark_timestamps.get((request.state.organization_id, name_upper), 0)
    time_since = now_ts - last_time

    if time_since < cooldown:
        remaining = int(cooldown - time_since)
        return JSONResponse(
            status_code=200,
            content={
                "success": False,
                "alreadyMarked": True,
                "name": name_upper,
                "message": f"Attendance for {name_upper} already marked recently. Please wait {remaining}s.",
                "remainingCooldown": remaining
            }
        )

    snapshot_url = ""

    # Calculate On-Time vs Late
    status = "On Time"
    try:
        start_t = datetime.strptime(settings["office_start_time"], "%H:%M").time()
        grace_min = settings["late_grace_minutes"]
        late_limit = (datetime.combine(date.today(), start_t) + timedelta(minutes=grace_min)).time()
        if now.time() > late_limit:
            status = "Late"
    except Exception:
        status = "Present"

    new_record = {
        "id": f"ATT-{int(now_ts * 1000)}",
        "name": name_upper,
        "displayName": p_info.get("displayName", name_upper.replace("_", " ").title()),
        "department": p_info.get("department", "General"),
        "role": p_info.get("role", "Team Member"),
        "time": t_str,
        "date": d_str,
        "status": status,
        "confidence": round(req.confidence if req.confidence is not None else 98.0, 1),
        "method": req.method or "AI Facial Recognition",
        "snapshot": snapshot_url,
        "deviceInfo": req.deviceInfo,
        "timestamp": int(now_ts * 1000)
    }

    try:
        stored = supabase_create_attendance(request.state.organization_id, {
            "person_name": name_upper,
            "status": "Present" if status == "On Time" else status,
            "confidence": min(max((req.confidence if req.confidence is not None else 98.0) / 100, 0), 1),
            "captured_at": now.isoformat(),
            "snapshot_path": None,
            "method": req.method,
        })
        new_record["id"] = stored["id"]
        new_record["timestamp"] = stored.get("captured_at", now.isoformat())
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="Attendance service unavailable") from exc

    # Keep the local CSV as an offline export only; Supabase is the source of truth.
    # Supabase is the sole source of organization attendance data.

    # Update cooldown memory
    last_mark_timestamps[(request.state.organization_id, name_upper)] = now_ts

    # Broadcast event via WebSockets
    await broadcast_event("NEW_ATTENDANCE", new_record)

    return {
        "success": True,
        "alreadyMarked": False,
        "record": new_record,
        "message": f"Welcome {new_record['displayName']}! Attendance marked as {status} at {t_str}."
    }

def _person_embedding(path: str):
    """Embedding of an enrolled person's stored photo (cached per warm instance)."""
    if path in _engine_embedding_cache:
        return _engine_embedding_cache[path]
    image_bytes = download_face_image(path)
    rgb = np.array(Image.open(io.BytesIO(image_bytes)).convert("RGB"))
    found = face_engine.detect_faces(rgb)
    emb = None
    if found:
        # Use the largest face in the enrollment photo.
        best = max(found, key=lambda d: (d[0][2] - d[0][0]) * (d[0][3] - d[0][1]))
        emb = face_engine.embed_face(rgb, best[2])
    _engine_embedding_cache[path] = emb
    return emb

def _engine_match(frame_rgb, organization_id: str) -> Dict[str, Any]:
    """Blocking: find the closest enrolled person to the largest face in the frame."""
    found = face_engine.detect_faces(frame_rgb)
    if not found:
        return {"matched": False, "message": "No face detected. Face the camera in good light."}
    best = max(found, key=lambda d: (d[0][2] - d[0][0]) * (d[0][3] - d[0][1]))
    probe = face_engine.embed_face(frame_rgb, best[2])
    candidates = []
    for person in supabase_list_people(organization_id):
        path = person.get("image_path")
        if not path or not path.startswith(organization_id + "/"):
            continue
        emb = _person_embedding(path)
        if emb is not None:
            candidates.append((face_engine.similarity(probe, emb), person["name"]))
    if not candidates:
        return {"matched": False, "message": "No enrolled staff with a usable face photo. Enroll someone first."}
    score, name = max(candidates)
    if score < FACE_MIN_SIMILARITY:
        return {"matched": False, "message": "Face not recognized in your staff directory."}
    return {"matched": True, "name": name, "confidence": round(score * 100, 1)}

@app.post("/api/recognize_frame")
async def recognize_camera_frame(req: FrameRecognizeRequest, request: Request):
    if not req.frameBase64 or not req.frameBase64.startswith("data:image"):
        raise HTTPException(status_code=400, detail="Invalid frame")
    
    if HAS_FACE_ENGINE:
        try:
            frame_bytes = base64.b64decode(req.frameBase64.split(",", 1)[1], validate=True)
            frame_rgb = np.array(Image.open(io.BytesIO(frame_bytes)).convert("RGB"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Provide a valid image") from exc
        organization_id = request.state.organization_id
        outcome = await asyncio.to_thread(_engine_match, frame_rgb, organization_id)
        if outcome.get("matched") is not True:
            return outcome
        name, confidence = outcome["name"], outcome["confidence"]
        result = await mark_attendance(MarkAttendanceRequest(name=name, confidence=confidence), request)
        if isinstance(result, JSONResponse):
            return {"matched": True, "name": name, "confidence": confidence, **json.loads(result.body)}
        return {"matched": True, "name": name, "confidence": confidence, **result}

    if not HAS_FACE_RECOGNITION:
        raise HTTPException(status_code=503, detail="Face recognition is unavailable. Use manual check-in.")
    try:
        frame_bytes = base64.b64decode(req.frameBase64.split(",", 1)[1], validate=True)
        frame = np.array(Image.open(io.BytesIO(frame_bytes)).convert("RGB"))
        faces = face_recognition.face_encodings(frame)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Provide a valid image") from exc
    if len(faces) != 1:
        return {"matched": False, "message": "Position exactly one face in the camera."}
    organization_id = request.state.organization_id
    settings = {**DEFAULT_SETTINGS, **get_organization_settings(organization_id)}
    candidates = []
    for person in supabase_list_people(organization_id):
        path = person.get("image_path")
        if not path or not path.startswith(organization_id + "/"):
            continue
        image_bytes = download_face_image(path)
        encodings = face_recognition.face_encodings(np.array(Image.open(io.BytesIO(image_bytes)).convert("RGB")))
        if encodings:
            distance = float(face_recognition.face_distance([encodings[0]], faces[0])[0])
            candidates.append((distance, person["name"]))
    if not candidates or min(candidates)[0] > settings["confidence_threshold"]:
        return {"matched": False, "message": "Face not recognized in your staff directory."}
    distance, name = min(candidates)
    confidence = round((1 - distance) * 100, 1)
    result = await mark_attendance(MarkAttendanceRequest(name=name, confidence=confidence), request)
    if isinstance(result, JSONResponse):
        return {"matched": True, "name": name, "confidence": confidence, **json.loads(result.body)}
    return {"matched": True, "name": name, "confidence": confidence, **result}

@app.delete("/api/attendance/{record_id}")
async def delete_attendance_record(record_id: str, request: Request):
    try:
        supabase_delete_attendance(request.state.organization_id, record_id)
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="Attendance service unavailable") from exc
    await broadcast_event("ATTENDANCE_DELETED", {"id": record_id})
    return {"success": True, "message": "Record deleted"}

def csv_safe(value):
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value

@app.get("/api/attendance/export")
async def export_attendance(request: Request, format: str = Query("csv")):
    records = attendance_records(request.state.organization_id)
    if format.lower() == "json":
        return JSONResponse(content=records, headers={"Content-Disposition": "attachment; filename=attendance_export.json"})
    
    # Generate CSV
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Name", "Display Name", "Department", "Role", "Date", "Time", "Status", "Confidence (%)", "Method"])
    for r in records:
        writer.writerow([csv_safe(value) for value in [
            r.get("id", ""),
            r.get("name", ""),
            r.get("displayName", ""),
            r.get("department", ""),
            r.get("role", ""),
            r.get("date", ""),
            r.get("time", ""),
            r.get("status", ""),
            r.get("confidence", ""),
            r.get("method", "")
        ]])
    output.seek(0)
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=attendance_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"}
    )

# ----------------- Persons / Face Roster API ----------------- #

@app.get("/api/persons")
async def get_persons(request: Request):
    try:
        people_rows = supabase_list_people(request.state.organization_id)
        persons = [{
            "id": p["id"], "name": p["name"], "displayName": p["name"],
            "employeeId": p["employee_id"], "department": p.get("department"), "role": p.get("role"), "image": create_signed_image_url(p.get("image_path", "")),
            "registeredDate": p.get("created_at", "")[:10], "active": True,
        } for p in people_rows]
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="People service unavailable") from exc
    records = list_all_attendance(request.state.organization_id)
    
    # Enrich with attendance stats from the same organization.
    for p in persons:
        uname = p["name"].upper()
        p_records = [r for r in records if r.get("person_name", "").upper() == uname]
        p["totalAttendance"] = len({r.get("captured_at", "")[:10] for r in p_records})
        p["lastSeen"] = p_records[0].get("captured_at", "") if p_records else "Never"
    
    return persons

@app.post("/api/persons")
async def create_person(req: PersonCreateRequest, request: Request):
    uname = req.name.strip().upper()
    if not uname:
        raise HTTPException(status_code=400, detail="Person name is required")
    
    try:
        existing_people = supabase_list_people(request.state.organization_id)
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="People service unavailable") from exc
    for p in existing_people:
        if p["name"].upper() == uname:
            raise HTTPException(status_code=400, detail=f"Person '{uname}' is already registered.")
    persons = existing_people

    img_filename = f"{uuid.uuid4().hex}.jpg"
    img_data = None
    if req.imageBase64:
        try:
            raw = base64.b64decode(req.imageBase64.split(",", 1)[1], validate=True)
            image = Image.open(io.BytesIO(raw))
            image.thumbnail((1200, 1200))
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG")
            img_data = output.getvalue()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Provide a valid image file") from exc

    new_person = {
        "id": f"EMP-{uuid.uuid4().hex[:12].upper()}",
        "name": uname,
        "displayName": req.displayName or uname.replace("_", " ").title(),
        "department": req.department or "Engineering",
        "role": req.role or "Team Member",
        "email": req.email or f"{uname.lower().replace(' ', '.')}@company.ai",
        "image": f"/api/persons/photo/{img_filename}",
        "registeredDate": datetime.now().strftime("%Y-%m-%d"),
        "active": True
    }

    try:
        image_path = ""
        if img_data:
            image_path = upload_face_image(request.state.organization_id, img_filename, img_data)
        stored_person = supabase_create_person(request.state.organization_id, {
            "name": uname,
            "employee_id": new_person["id"],
            "department": req.department, "role": req.role, "email": req.email,
            "image_path": image_path or None,
        })
        new_person["id"] = stored_person["id"]
        new_person["image"] = create_signed_image_url(image_path)
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="Supabase enrollment service unavailable") from exc

    await broadcast_event("PERSON_REGISTERED", new_person)
    return {"success": True, "person": new_person, "message": f"Successfully enrolled {new_person['displayName']}."}

@app.delete("/api/persons/{name}")
async def delete_person(name: str, request: Request):
    uname = name.strip().upper()
    try:
        people_rows = supabase_list_people(request.state.organization_id)
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="People service unavailable") from exc
    deleted_person = next((p for p in people_rows if p["name"].upper() == uname), None)
    if not deleted_person:
        raise HTTPException(status_code=404, detail=f"Person '{uname}' not found")
    
    try:
        if deleted_person and deleted_person.get("id"):
            supabase_delete_person(request.state.organization_id, deleted_person["id"])
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="Supabase deletion service unavailable") from exc

    await broadcast_event("PERSON_DELETED", {"name": uname})
    return {"success": True, "message": f"Person '{uname}' deleted."}

DEFAULT_AVATAR_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 24 24" fill="none" stroke="#06b6d4" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>"""

@app.get("/api/persons/photo/{filename}")
async def get_person_photo(filename: str):
    return Response(content=DEFAULT_AVATAR_SVG, media_type="image/svg+xml")

@app.get("/api/snapshots/{filename}")
async def get_snapshot_photo(filename: str):
    raise HTTPException(status_code=404, detail="Use organization-scoped signed storage URLs")

# ----------------- Analytics & Intelligence API ----------------- #

@app.get("/api/analytics")
async def get_analytics(request: Request):
    try:
        persons = supabase_list_people(request.state.organization_id)
        attendance_rows = list_all_attendance(request.state.organization_id)
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="Analytics service unavailable") from exc
    records = attendance_records(request.state.organization_id)
    total_persons = len(persons)
    
    today_str = datetime.now().date().isoformat()
    today_records = [r for r in records if r.get("date") == today_str]
    
    unique_present_names = {r["name"].upper() for r in today_records}
    present_count = len(unique_present_names)
    absent_count = max(0, total_persons - present_count)
    
    first_arrivals = {}
    for record in sorted(today_records, key=lambda r: r["time"]):
        first_arrivals.setdefault(record["name"].upper(), record)
    on_time_count = sum(r["status"] == "On Time" for r in first_arrivals.values())
    late_count = sum(r["status"] == "Late" for r in first_arrivals.values())
    
    attendance_rate = round((present_count / total_persons * 100), 1) if total_persons > 0 else 0
    on_time_rate = round((on_time_count / present_count * 100), 1) if present_count > 0 else 100

    # Hourly check-in distribution (from 06:00 to 20:00)
    hourly_distribution = {f"{h:02d}:00": 0 for h in range(6, 21)}
    for r in today_records:
        try:
            t = datetime.strptime(r.get("time", ""), "%H:%M:%S")
            hour_key = f"{t.hour:02d}:00"
            if hour_key in hourly_distribution:
                hourly_distribution[hour_key] += 1
        except Exception:
            pass

    # Past 7 Days Trend
    trend_7days = []
    for i in range(6, -1, -1):
        target_date = datetime.now() - timedelta(days=i)
        d_str = target_date.date().isoformat()
        label = target_date.strftime("%a %d")
        d_records = [r for r in records if r.get("date") == d_str]
        present_d = len({r["name"].upper() for r in d_records})
        late_d = sum(1 for r in d_records if r.get("status") == "Late")
        trend_7days.append({
            "date": d_str,
            "label": label,
            "present": present_d,
            "late": late_d,
            "total": total_persons
        })

    # Department Breakdown
    dept_map = {}
    for p in persons:
        dept = p.get("department", "Other")
        dept_map[dept] = dept_map.get(dept, 0) + 1
        
    dept_breakdown = [{"department": d, "count": c} for d, c in dept_map.items()]

    return {
        "summary": {
            "totalRegistered": total_persons,
            "presentToday": present_count,
            "absentToday": absent_count,
            "onTimeToday": on_time_count,
            "lateToday": late_count,
            "attendanceRate": attendance_rate,
            "onTimeRate": on_time_rate,
            "peakHour": max(hourly_distribution.items(), key=lambda x: x[1])[0] if any(hourly_distribution.values()) else "09:00"
        },
        "hourly": [{"hour": h, "count": c} for h, c in hourly_distribution.items()],
        "trend7Days": trend_7days,
        "departmentBreakdown": dept_breakdown,
        "recentLogs": records[:10]
    }

# ----------------- Settings API ----------------- #

@app.get("/api/settings")
async def get_settings(request: Request):
    return {**DEFAULT_SETTINGS, **get_organization_settings(request.state.organization_id)}

@app.post("/api/settings")
async def update_settings(settings: SettingsModel, request: Request):
    data = settings.model_dump()
    save_organization_settings(request.state.organization_id, data)
    await broadcast_event("SETTINGS_UPDATED", data)
    return {"success": True, "settings": data, "message": "Settings updated successfully."}

# ----------------- WebSocket Live Feed ----------------- #

@app.websocket("/ws/live")
async def websocket_live_feed(websocket: WebSocket):
    await websocket.close(code=1008, reason="Use authenticated HTTP polling")

# Serve Frontend Static Assets and Main Index
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h1>AI Attendance System - Ready</h1>")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)
