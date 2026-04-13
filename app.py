import os
import logging
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash
import tempfile
from dotenv import load_dotenv
import re
import json
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from werkzeug.security import check_password_hash, generate_password_hash
from modules.interview_analyzer.interview_summarize import VideoProcessor
from modules.job_matching.text_extractor import extract_text_from_file
from modules.job_matching.matching import ResumeJobMatcher
from modules.job_matching.job_parser import JobDescriptionParser
from modules.job_matching.resume_parser import ResumeParser
from modules.database import init_db
from modules.database import db as db_module
from modules.database.models import Application as ApplicationModel
from modules.database.models import Job as JobModel
from modules.database.models import User as UserModel
from modules.database.models import InterviewResult as InterviewResultModel


CV_JOB_TITLE = "__CV__"  # Kullanıcının CV'sini ayrı bir kayıtta tutmak için sabit job adı


def get_or_create_cv_job(db):
    """
    CV depolama için tek bir Job kaydı kullanır (job uygulamasıyla karışmasın diye).
    Modülleri değiştirmeden mevcut Job/Application tablolarını güvenli şekilde kullanır.
    """
    cv_job = db.query(JobModel).filter(JobModel.title == CV_JOB_TITLE).first()
    if cv_job is None:
        cv_job = JobModel(title=CV_JOB_TITLE, description="CV depolama alanı")
        db.add(cv_job)
        db.flush()
    return cv_job


def enrich_interview(transcript: str) -> dict:
    """
    VideoProcessor'dan gelen transkripti alıp işveren için daha açıklanabilir bir
    skorlama seti üretir.

    Not: Bu aşamada modüller değişmez; yalnızca route katmanında ek hesaplama yapılır.
    """
    text = (transcript or "").strip()
    if not text:
        return {
            "communication_score": 0.0,
            "confidence_score": 0.0,
            "technical_score": 0.0,
            "english_level": "—",
            "strengths": [],
            "weaknesses": ["Transkript bulunamadı."],
            "overall_score": 0.0,
        }

    # Basit ölçümler
    words = re.findall(r"[A-Za-z']+", text)
    lower_words = [w.lower() for w in words]
    sentences = re.split(r"[.!?]+", text)
    sentences = [s.strip() for s in sentences if s.strip()]

    word_count = max(1, len(words))
    sentence_count = max(1, len(sentences))

    avg_sentence_len = word_count / sentence_count
    long_words = [w for w in lower_words if len(w) >= 7]
    long_word_ratio = len(long_words) / word_count
    unique_ratio = len(set(lower_words)) / word_count

    # Belirsizlik ifadeleri (güven)
    uncertainty_markers = [
        "maybe",
        "i think",
        "probably",
        "sort of",
        "kind of",
        "maybe",
        "might",
        "perhaps",
        "um",
        "uh",
        "you know",
    ]
    lower_text = text.lower()
    uncertainty_hits = sum(1 for m in uncertainty_markers if m in lower_text)

    uncertainty_penalty = min(40.0, uncertainty_hits * 6.0)
    confidence_score = max(0.0, 70.0 - uncertainty_penalty + min(20.0, avg_sentence_len * 2.0))

    # İletişim (anlaşılırlık): cümle uzunluğu + noktalama çeşitliliği + doldurucu kelime azlığı
    filler_hits = sum(1 for w in ["um", "uh", "you know", "like"] if w in lower_text)
    punctuation_diversity = min(1.0, (lower_text.count(",") + lower_text.count(";") + lower_text.count(":")) / max(1, sentence_count))
    clarity_base = 35.0 + min(35.0, avg_sentence_len * 3.0) + (punctuation_diversity * 20.0)
    communication_score = max(0.0, min(100.0, clarity_base - (filler_hits * 8.0)))

    # Teknik skoru: genel teknik anahtar kelime yoğunluğu
    tech_keywords = [
        "python",
        "sql",
        "machine",
        "learning",
        "deep",
        "model",
        "data",
        "algorithm",
        "regression",
        "classification",
        "api",
        "faiss",
        "transformer",
        "neural",
        "pytorch",
        "tensorflow",
        "docker",
    ]
    tech_hits = sum(1 for kw in tech_keywords if kw in lower_text)
    technical_score = max(0.0, min(100.0, 25.0 + tech_hits * 8.0))

    # İngilizce seviyesi (A1-C2) - heuristik
    # Uzun kelime oranı ve cümle uzunluğunu ana sinyal olarak kullanıyoruz.
    if avg_sentence_len <= 7 and long_word_ratio < 0.05:
        english_level = "A1"
    elif long_word_ratio < 0.08:
        english_level = "A2"
    elif long_word_ratio < 0.12:
        english_level = "B1"
    elif long_word_ratio < 0.17:
        english_level = "B2"
    elif long_word_ratio < 0.22:
        english_level = "C1"
    else:
        english_level = "C2"

    # Strengths / Weaknesses (Türkçe)
    strengths = []
    if communication_score >= 70:
        strengths.append("Açık ve akıcı iletişim")
    if confidence_score >= 65:
        strengths.append("Güvenli anlatım")
    if technical_score >= 60:
        strengths.append("Teknik derinlik")
    if ("problem" in lower_text) or ("solution" in lower_text) or ("example" in lower_text) or ("sonuç" in lower_text):
        strengths.append("Problem-çözüm anlatımı")

    weaknesses = []
    if communication_score < 60:
        weaknesses.append("İletişimde netlik eksik")
    if confidence_score < 55:
        weaknesses.append("Güven ifadesi zayıf")
    if technical_score < 60:
        weaknesses.append("Teknik derinlik sınırlı")
    if uncertainty_hits > 2:
        weaknesses.append("Belirsizlik belirten ifadeler fazla")

    # Çok kısa transcriptlerde en az bir weakness döndür
    if not weaknesses:
        weaknesses = ["Geliştirme alanı sınırlı, ancak daha fazla örnek ile güçlendirilebilir."]

    overall_score = (
        0.4 * float(communication_score)
        + 0.3 * float(confidence_score)
        + 0.3 * float(technical_score)
    )

    return {
        "communication_score": round(float(communication_score), 2),
        "confidence_score": round(float(confidence_score), 2),
        "technical_score": round(float(technical_score), 2),
        "english_level": english_level,
        "strengths": strengths,
        "weaknesses": weaknesses,
        "overall_score": round(float(overall_score), 2),
    }

# Initialize Flask app
load_dotenv()
app = Flask(__name__)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
app.secret_key = (
    os.getenv("SECRET_KEY")
    or os.getenv("FLASK_SECRET_KEY")
    or "dev-secret-key"
)

# Directories for uploads and ensuring they exist
UPLOAD_FOLDER = os.path.join(os.getcwd(), 'static/uploads')
VIDEO_FOLDER = os.path.join(UPLOAD_FOLDER, 'videos')
RESUME_FOLDER = os.path.join(UPLOAD_FOLDER, 'resumes')
JOB_FOLDER = os.path.join(UPLOAD_FOLDER, 'jobs')
LOG_FOLDER = os.path.join(os.getcwd(), 'logs')
os.makedirs(VIDEO_FOLDER, exist_ok=True)
os.makedirs(RESUME_FOLDER, exist_ok=True)
os.makedirs(JOB_FOLDER, exist_ok=True)
os.makedirs(LOG_FOLDER, exist_ok=True)

# Set up logging configuration
log_file_path = os.path.join(LOG_FOLDER, 'app.log')
logging.basicConfig(level=logging.DEBUG,
                    format='%(asctime)s - %(levelname)s - %(message)s',
                    handlers=[
                        logging.FileHandler(log_file_path),
                        logging.StreamHandler()
                    ])
logger = logging.getLogger()

app.config['VIDEO_FOLDER'] = VIDEO_FOLDER
app.config['RESUME_FOLDER'] = RESUME_FOLDER
app.config['JOB_FOLDER'] = JOB_FOLDER

# DB init: sadece modellerin tablolarını oluşturur, mevcut endpoint mantığını değiştirmez.
init_db(app)

# Flask-Login setup
login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)


class AuthUser(UserMixin):
    """
    ORM modelini doğrudan UserMixin'e extend etmeden Flask-Login uyumluluğu sağlamak için
    ince bir adapter kullanıyoruz.
    """

    def __init__(self, user_model: UserModel):
        self._user = user_model

    @property
    def email(self) -> str:
        return self._user.email

    @property
    def role(self) -> str:
        return self._user.role

    def get_id(self) -> str:
        return str(self._user.id)


@login_manager.user_loader
def load_user(user_id: str):
    if db_module.SessionLocal is None:
        return None

    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        return None

    db = db_module.SessionLocal()
    try:
        user = db.get(UserModel, user_id_int)
        if user is None:
            return None
        return AuthUser(user)
    finally:
        db.close()


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    email_value = ""
    role_value = "job_seeker"

    if request.method == "POST":
        email_value = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        role_value = (request.form.get("role") or "job_seeker").strip()

        if not email_value or not password:
            error = "Email ve şifre gerekli."
        elif role_value not in ("job_seeker", "employer"):
            error = "Geçersiz rol seçimi."
        else:
            db = db_module.SessionLocal()
            try:
                existing = db.query(UserModel).filter(UserModel.email == email_value).first()
                if existing is not None:
                    error = "Bu email zaten kayıtlı."
                else:
                    hashed = generate_password_hash(password)
                    user = UserModel(email=email_value, password=hashed, role=role_value)
                    db.add(user)
                    db.commit()
                    return render_template("login.html", error=None, email=email_value)
            finally:
                db.close()

    return render_template("register.html", error=error, email=email_value, role=role_value)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    email_value = ""

    if request.method == "POST":
        email_value = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if not email_value or not password:
            error = "Email ve şifre gerekli."
        else:
            db = db_module.SessionLocal()
            try:
                user = db.query(UserModel).filter(UserModel.email == email_value).first()
                if user is None or not check_password_hash(user.password, password):
                    error = "Giriş başarısız. Email veya şifre hatalı."
                else:
                    login_user(AuthUser(user))
                    return redirect(url_for("home"))
            finally:
                db.close()

    return render_template("login.html", error=error, email=email_value)


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("home"))


@app.route("/create_job", methods=["GET", "POST"])
@login_required
def create_job():
    error = None

    if current_user.role != "employer":
        return render_template("error.html"), 403

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = request.form.get("description") or ""

        if not title or not description.strip():
            error = "Job title ve açıklama zorunlu."
        else:
            try:
                db = db_module.SessionLocal()
                try:
                    job = JobModel(title=title, description=description)
                    db.add(job)
                    db.commit()
                    return redirect(url_for("jobs"))
                finally:
                    db.close()
            except Exception as db_err:
                logger.error(f"Job create failed: {db_err}")
                error = "Job kaydedilemedi."

    return render_template("create_job.html", error=error)


@app.route("/jobs", methods=["GET"])
def jobs():
    try:
        db = db_module.SessionLocal()
        try:
            jobs_list = db.query(JobModel).all()
        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Job list failed: {db_err}")
        jobs_list = []

    return render_template("jobs.html", jobs=jobs_list)


@app.route("/job/<int:job_id>/candidates", methods=["GET"])
@login_required
def candidates_for_job(job_id: int):
    # Sadece employer erişebilir
    if current_user.role != "employer":
        return render_template("error.html"), 403

    # Job yoksa 404 dön
    try:
        db = db_module.SessionLocal()
        try:
            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if job is None:
                return render_template("error.html"), 404

            # Template tarafında session kapandıktan sonra lazy attribute yüklememek için
            # job bilgisini düz veri olarak çıkarıyoruz.
            job_info = {"id": job.id, "title": job.title}

            # Aynı job'a ait uygulamalar + kullanıcı bilgisi
            applications = (
                db.query(ApplicationModel, UserModel)
                .join(UserModel, ApplicationModel.user_id == UserModel.id)
                .filter(ApplicationModel.job_id == job_id)
                .all()
            )

            skills = ["Python", "Machine Learning", "SQL", "Deep Learning"]
            ranked_candidates = []

            # Basit anahtar kelime filtreleme (isteğe bağlı)
            filter_query = (request.args.get("filter") or "").strip()
            keywords = []
            if filter_query:
                normalized = filter_query.lower().replace(",", " ")
                keywords = [k for k in normalized.split() if k]

            # Job skill bilgisini dışarı alalım; tüm adaylar için aynı.
            job_data = JobDescriptionParser(job.description or "").summarize(skills)
            job_skills = job_data.get("skills", []) if isinstance(job_data, dict) else []

            # Her kullanıcı için en son InterviewResult.score'u çekelim.
            user_ids = sorted({u.id for _, u in applications})
            latest_interview_by_user = {}
            if user_ids:
                interview_rows = (
                    db.query(InterviewResultModel)
                    .filter(InterviewResultModel.user_id.in_(user_ids))
                    .order_by(InterviewResultModel.user_id.asc(), InterviewResultModel.id.desc())
                    .all()
                )
                for row in interview_rows:
                    # order_by user_id asc + id desc sayesinde ilk gelen en güncel olur.
                    if row.user_id not in latest_interview_by_user:
                        latest_interview_by_user[row.user_id] = row

            for application, user in applications:
                resume_text = application.resume_text or ""

                # Resume/Job analiz mantığını bozmadan yeniden kullanıyoruz.
                if not resume_text.strip():
                    cv_score = 0.0
                    resume_skills = []
                    matched_skills = []
                    missing_skills = job_skills
                    explanation = "Resume verisi bulunamadı."
                else:
                    resume_data = ResumeParser(resume_text).summarize(skills)
                    match_score = ResumeJobMatcher(resume_data, job_data).calculate_total_match_score()

                    cv_score = match_score.get("total_match_score") if isinstance(match_score, dict) else None
                    cv_score = float(cv_score) if cv_score is not None else 0.0

                    resume_skills = resume_data.get("skills", []) if isinstance(resume_data, dict) else []

                    # Explainability: matched/missing skills
                    matched_skills = sorted(set(resume_skills).intersection(set(job_skills)))
                    missing_skills = sorted(set(job_skills).difference(set(resume_skills)))

                    if matched_skills and missing_skills:
                        matched_str = ", ".join(matched_skills)
                        missing_str = ", ".join(missing_skills)
                        explanation = f"Güçlü beceriler: {matched_str}, ancak eksik: {missing_str}."
                    elif matched_skills and not missing_skills:
                        matched_str = ", ".join(matched_skills)
                        explanation = f"Gerekli becerilerden eşleşenler: {matched_str}."
                    else:
                        missing_str = ", ".join(missing_skills) if missing_skills else "—"
                        explanation = f"Eşleşen beceri bulunamadı. Eksikler: {missing_str}."

                # Application tablosuna skor kaydet (AI matching mantığı yok; sadece hesaplama)
                application.match_score = cv_score

                # Video score (missing video safe): en son interview yoksa 0
                latest_interview = latest_interview_by_user.get(user.id)
                raw_video_score = latest_interview.score if latest_interview is not None else 0
                video_score = float(raw_video_score) if raw_video_score is not None else 0.0

                final_score = (0.7 * float(cv_score)) + (0.3 * video_score)

                # Filtre uygula (resume_text + resume_skills üzerinden)
                if keywords:
                    resume_text_lower = resume_text.lower()
                    resume_skills_lower = " ".join(resume_skills).lower()
                    is_match = any(
                        (kw in resume_text_lower) or (kw in resume_skills_lower)
                        for kw in keywords
                    )
                    if not is_match:
                        continue

                ranked_candidates.append(
                    {
                        "user_id": user.id,
                        "email": user.email,
                        "cv_score": float(cv_score),
                        "video_score": float(video_score),
                        "final_score": float(final_score),
                        "matched_skills": matched_skills,
                        "missing_skills": missing_skills,
                        "explanation": explanation,
                    }
                )

            db.commit()

            # Sort: highest final_score first
            ranked_candidates.sort(key=lambda x: x["final_score"], reverse=True)

        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Candidates ranking failed: {db_err}")
        return render_template("error.html"), 500

    return render_template("candidates.html", job=job_info, candidates=ranked_candidates, filter_query=filter_query)


@app.route("/job/<int:job_id>/applications", methods=["GET"])
@login_required
def job_applications(job_id: int):
    if current_user.role != "employer":
        return render_template("error.html"), 403

    try:
        db = db_module.SessionLocal()
        try:
            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if job is None:
                return render_template("error.html"), 404

            applications = (
                db.query(ApplicationModel, UserModel)
                .join(UserModel, ApplicationModel.user_id == UserModel.id)
                .filter(ApplicationModel.job_id == job_id)
                .all()
            )

            user_ids = sorted({u.id for _, u in applications})
            latest_interview_by_user = {}
            if user_ids:
                interview_rows = (
                    db.query(InterviewResultModel)
                    .filter(InterviewResultModel.user_id.in_(user_ids))
                    .order_by(InterviewResultModel.user_id.asc(), InterviewResultModel.id.desc())
                    .all()
                )
                for row in interview_rows:
                    if row.user_id not in latest_interview_by_user:
                        latest_interview_by_user[row.user_id] = row

            cards = []
            for app_row, user in applications:
                cv_score = float(app_row.match_score) if app_row.match_score is not None else 0.0

                latest_interview = latest_interview_by_user.get(user.id)
                interview_score = (
                    float(latest_interview.score)
                    if latest_interview is not None and latest_interview.score is not None
                    else 0.0
                )

                overall_score = (
                    float(app_row.overall_score)
                    if app_row.overall_score is not None
                    else (cv_score * 0.6 + interview_score * 0.4)
                )

                english_level = (
                    latest_interview.english_level
                    if latest_interview is not None and latest_interview.english_level
                    else "—"
                )

                cards.append(
                    {
                        "user_id": user.id,
                        "name": user.email.split("@")[0] if user.email and "@" in user.email else user.email,
                        "email": user.email,
                        "overall_score": overall_score,
                        "english_level": english_level,
                    }
                )

            cards.sort(key=lambda x: x["overall_score"], reverse=True)
        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Job applications view failed: {db_err}")
        return render_template("error.html"), 500

    return render_template("applications.html", job_title=job.title, job_id=job_id, cards=cards)


@app.route("/profile/<int:user_id>", methods=["GET"])
@login_required
def profile(user_id: int):
    if current_user.role != "employer":
        return render_template("error.html"), 403

    try:
        db = db_module.SessionLocal()
        try:
            user = db.query(UserModel).filter(UserModel.id == user_id).first()
            if user is None:
                return render_template("error.html"), 404

            cv_job = get_or_create_cv_job(db)
            latest_cv = (
                db.query(ApplicationModel)
                .filter(
                    ApplicationModel.user_id == user_id,
                    ApplicationModel.job_id == cv_job.id,
                )
                .order_by(ApplicationModel.id.desc())
                .first()
            )

            latest_interview = (
                db.query(InterviewResultModel)
                .filter(InterviewResultModel.user_id == user_id)
                .order_by(InterviewResultModel.id.desc())
                .first()
            )

            cv_text = latest_cv.resume_text if latest_cv is not None else ""
            cv_score = latest_cv.match_score if latest_cv is not None else None

            strengths = []
            weaknesses = []
            if latest_interview is not None:
                if latest_interview.strengths:
                    try:
                        strengths = json.loads(latest_interview.strengths)
                    except Exception:
                        strengths = [str(latest_interview.strengths)]
                if latest_interview.weaknesses:
                    try:
                        weaknesses = json.loads(latest_interview.weaknesses)
                    except Exception:
                        weaknesses = [str(latest_interview.weaknesses)]

            interview = {}
            if latest_interview is not None:
                interview = {
                    "transcript": latest_interview.transcript,
                    "summary": latest_interview.summary,
                    "overall_score": float(latest_interview.score) if latest_interview.score is not None else 0.0,
                    "communication_score": float(latest_interview.communication_score) if latest_interview.communication_score is not None else 0.0,
                    "confidence_score": float(latest_interview.confidence_score) if latest_interview.confidence_score is not None else 0.0,
                    "technical_score": float(latest_interview.technical_score) if latest_interview.technical_score is not None else 0.0,
                    "english_level": latest_interview.english_level if latest_interview.english_level else "—",
                    "strengths": strengths,
                    "weaknesses": weaknesses,
                }
        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Profile view failed: {db_err}")
        return render_template("error.html"), 500

    return render_template(
        "profile.html",
        user_email=user.email,
        cv_text=cv_text,
        cv_score=cv_score,
        interview=interview,
    )


@app.route("/candidate/<int:user_id>", methods=["GET"])
@login_required
def candidate_detail(user_id: int):
    # Sadece employer erişebilir
    if current_user.role != "employer":
        return render_template("error.html"), 403

    try:
        db = db_module.SessionLocal()
        try:
            user = db.query(UserModel).filter(UserModel.id == user_id).first()
            if user is None:
                return render_template("error.html"), 404

            latest_application = (
                db.query(ApplicationModel)
                .filter(ApplicationModel.user_id == user_id)
                .order_by(ApplicationModel.id.desc())
                .first()
            )

            latest_interview = (
                db.query(InterviewResultModel)
                .filter(InterviewResultModel.user_id == user_id)
                .order_by(InterviewResultModel.id.desc())
                .first()
            )

            candidate_email = user.email
            cv_text = latest_application.resume_text if latest_application is not None else ""
            latest_match_score = latest_application.match_score if latest_application is not None else None

            transcript = latest_interview.transcript if latest_interview is not None else ""
            summary = latest_interview.summary if latest_interview is not None else ""
            video_score = float(latest_interview.score) if latest_interview is not None and latest_interview.score is not None else 0.0

        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Candidate detail failed: {db_err}")
        return render_template("error.html"), 500

    return render_template(
        "candidate_detail.html",
        user_email=candidate_email,
        cv_text=cv_text,
        match_score=latest_match_score,
        transcript=transcript,
        summary=summary,
        video_score=video_score,
    )


@app.route("/apply/<int:job_id>", methods=["POST"])
@login_required
def apply_to_job(job_id: int):
    # Sadece job_seeker'lar başvurabilir.
    if current_user.role != "job_seeker":
        return render_template("error.html"), 403

    try:
        db = db_module.SessionLocal()
        try:
            user_id = int(current_user.get_id())

            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if job is None:
                flash("İstenen job bulunamadı.")
                return redirect(url_for("jobs"))

            # Duplicate application engeli (aynı kullanıcı aynı job'a bir kez).
            existing = (
                db.query(ApplicationModel)
                .filter(
                    ApplicationModel.user_id == user_id,
                    ApplicationModel.job_id == job_id,
                )
                .first()
            )
            if existing is not None:
                flash("Bu job için zaten başvuru yapılmış.")
                return redirect(url_for("jobs"))

            # Kullanıcının kayıtlı CV'sini al.
            cv_job = get_or_create_cv_job(db)

            latest_cv = (
                db.query(ApplicationModel)
                .filter(
                    ApplicationModel.user_id == user_id,
                    ApplicationModel.job_id == cv_job.id,
                )
                .order_by(ApplicationModel.id.desc())
                .first()
            )

            if latest_cv is None or not latest_cv.resume_text:
                flash("Lütfen önce CV yükleyin")
                return redirect(url_for("jobs"))

            cv_score = float(latest_cv.match_score) if latest_cv.match_score is not None else 0.0

            latest_interview = (
                db.query(InterviewResultModel)
                .filter(InterviewResultModel.user_id == user_id)
                .order_by(InterviewResultModel.id.desc())
                .first()
            )
            interview_score = float(latest_interview.score) if latest_interview is not None and latest_interview.score is not None else 0.0
            overall_score = (cv_score * 0.6) + (interview_score * 0.4)

            new_row = ApplicationModel(
                user_id=user_id,
                job_id=job_id,
                resume_text=latest_cv.resume_text,
                match_score=cv_score,
                interview_score=interview_score,
                overall_score=overall_score,
            )
            db.add(new_row)
            db.commit()
            flash("Başvuru başarıyla yapıldı")
            return redirect(url_for("jobs"))
        finally:
            db.close()
    except Exception as db_err:
        logger.error(f"Apply failed (ignored): {db_err}")
        flash("Başvuru sırasında bir hata oluştu.")
        return redirect(url_for("jobs"))

# Home page route
@app.route('/')
def home():
    return render_template('home.html')  # Template with options: Resume or Interview Analysis

# Resume analysis upload page
@app.route('/resume_job_upload')
def upload_resume_job_page():
    return render_template('resume_job_upload.html')  # Page to upload resume and job description

# Video upload page
@app.route('/upload_interview')
def upload_interview_page():
    return render_template('upload_interview.html')  # Page to upload videos

# Resume and Job Description Analysis route
@app.route('/resume_job_analysis', methods=['POST'])
def analyze_resume_job():
    if 'resume' not in request.files or 'job_description' not in request.files:
        logger.error("Both resume and job description files must be uploaded.")
        return jsonify({"error": "Both resume and job description files must be uploaded."}), 400

    resume = request.files['resume']
    job_description = request.files['job_description']

    if resume.filename == '' or job_description.filename == '':
        logger.error("Both resume and job description files must be selected.")
        return jsonify({"error": "Both resume and job description files must be selected."}), 400

    try:
        # Save resume and job description files
        resume_path = os.path.join(app.config['RESUME_FOLDER'], resume.filename)
        job_path = os.path.join(app.config['JOB_FOLDER'], job_description.filename)
        resume.save(resume_path)
        job_description.save(job_path)

        logger.info(f"Saved resume to {resume_path}")
        logger.info(f"Saved job description to {job_path}")

        # Extract text from files
        resume_text = extract_text_from_file(resume_path)
        job_text = extract_text_from_file(job_path)

        logger.debug(f"Extracted resume text: {resume_text[:100]}")  # Log the first 100 characters
        logger.debug(f"Extracted job description text: {job_text[:100]}")  # Log the first 100 characters

        # Analyze resume and job description
        skills = ["Python", "Machine Learning", "SQL", "Deep Learning"]
        resume_data = ResumeParser(resume_text).summarize(skills)
        job_data = JobDescriptionParser(job_text).summarize(skills)
        logger.info(f"Parsed resume data: {resume_data}")
        logger.info(f"Parsed job data: {job_data}")

        match_score = ResumeJobMatcher(resume_data, job_data).calculate_total_match_score()
        logger.info(f"Match score: {match_score}")

        # Login olmuş kullanıcıysa CV'yi bağımsız bir kayda kaydet.
        # Analiz mantığını bozmaz; sadece DB kaydı ekler.
        if current_user.is_authenticated:
            total_match_score = None
            if isinstance(match_score, dict):
                total_match_score = match_score.get("total_match_score")

            try:
                db = db_module.SessionLocal()
                try:
                    user_id = int(current_user.get_id())

                    cv_job = get_or_create_cv_job(db)

                    existing_cv = (
                        db.query(ApplicationModel)
                        .filter(
                            ApplicationModel.user_id == user_id,
                            ApplicationModel.job_id == cv_job.id,
                        )
                        .order_by(ApplicationModel.id.desc())
                        .first()
                    )

                    if existing_cv is not None:
                        existing_cv.resume_text = resume_text
                        existing_cv.match_score = total_match_score

                        # Aşağıdaki satır, kullanıcı CV'si tekrar yüklenince oluşabilecek
                        # eski CV kayıtlarını temizler (duplicate engeli).
                        db.query(ApplicationModel).filter(
                            ApplicationModel.user_id == user_id,
                            ApplicationModel.job_id == cv_job.id,
                            ApplicationModel.id != existing_cv.id,
                        ).delete(synchronize_session=False)
                    else:
                        application = ApplicationModel(
                            user_id=user_id,
                            job_id=cv_job.id,
                            resume_text=resume_text,
                            match_score=total_match_score,
                        )
                        db.add(application)

                    db.commit()
                    flash("CV başarıyla kaydedildi")
                finally:
                    db.close()
            except Exception as db_err:
                logger.error(f"CV save failed (ignored): {db_err}")

        return render_template('match_result.html', match_score=match_score)

    except Exception as e:
        logger.error(f"Error occurred: {e}")
        return jsonify({"error": str(e)}), 500


# Interview analysis route
@app.route('/interview_analysis', methods=['POST'])
def analyze_video():
    if 'video' not in request.files:
        logger.error("No video file uploaded.")
        return jsonify({"error": "No video file uploaded."}), 400

    video = request.files['video']
    if video.filename == '':
        logger.error("No video file selected.")
        return jsonify({"error": "No video file selected."}), 400

    temp_video = None
    try:
        # Save video file temporarily
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(video.filename)[1]) as temp_file:
            video.save(temp_file.name)
            temp_video = temp_file.name

            # Process the video
            video_processor = VideoProcessor()
            response = video_processor.process_video(temp_video)

            # Interview çıktısını işveren için daha açıklanabilir hale getiriyoruz.
            enriched = {}
            transcript = ""
            summary = ""
            if isinstance(response, dict):
                transcript = response.get("transcript") or ""
                summary = response.get("summary") or ""
                enriched = enrich_interview(transcript)
                response.update(enriched)

            # Login olmuş kullanıcı varsa interview analiz sonucunu veritabanına kaydet.
            # Analiz modülleri dokunulmaz; sadece route katmanında ekstra alanlar kaydedilir.
            if current_user.is_authenticated:
                try:
                    db = db_module.SessionLocal()
                    try:
                        user_id = int(current_user.get_id())
                        score = float(enriched.get("overall_score")) if enriched else None

                        interview_row = InterviewResultModel(
                            user_id=user_id,
                            transcript=transcript,
                            summary=summary,
                            score=score,
                            communication_score=enriched.get("communication_score"),
                            confidence_score=enriched.get("confidence_score"),
                            technical_score=enriched.get("technical_score"),
                            english_level=enriched.get("english_level"),
                            strengths=json.dumps(enriched.get("strengths", []), ensure_ascii=False),
                            weaknesses=json.dumps(enriched.get("weaknesses", []), ensure_ascii=False),
                        )
                        db.add(interview_row)
                        db.commit()
                        logger.info("InterviewResult saved to database (enriched).")
                    finally:
                        db.close()
                except Exception as db_err:
                    # Analiz çıktısını bozmamak için DB hatalarını yutuyoruz.
                    logger.error(f"DB save failed (ignored): {db_err}")

        # Render results page with analysis
        return render_template('interview_result.html', response=response)

    except Exception as e:
        logger.error(f"Error occurred: {e}")
        return jsonify({"error": str(e)}), 500

    finally:
        if temp_video:
            try:
                os.remove(temp_video)
            except PermissionError:
                logger.warning(f"Could not remove file: {temp_video}. It may be in use.")


# Main function to run the app
if __name__ == "__main__":
    app.run(debug=True)
