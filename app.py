import os
import logging
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash
import tempfile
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

# Initialize Flask app
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key")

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
            # Kullanıcıların görebileceği gerçek iş ilanlarını listele.
            # CV depolama için oluşturulan Job'ları dışarıda tutuyoruz.
            jobs_list = db.query(JobModel).filter(~JobModel.title.like("CV - %")).all()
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

    # Basit keyword filtreleme (CV metni + beceriler üzerinden)
    raw_filter = (request.args.get("q") or "").strip()
    filter_keywords = []
    if raw_filter:
        # Virgül/boşluk ayırıcı olarak kullanıyoruz.
        parts = raw_filter.replace(",", " ").split()
        filter_keywords = [p.strip().lower() for p in parts if p.strip()]

    # Job yoksa 404 dön
    try:
        db = db_module.SessionLocal()
        try:
            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if job is None:
                return render_template("error.html"), 404
            if getattr(job, "title", "") and job.title.startswith("CV -"):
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

                # Filtre uygunsa ekle (resume_text + resume_skills üzerinden)
                if filter_keywords:
                    resume_text_l = resume_text.lower()
                    resume_skills_l = [s.lower() for s in resume_skills] if isinstance(resume_skills, list) else []
                    is_match = any(
                        (k in resume_text_l) or (k in resume_skills_l)
                        for k in filter_keywords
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

    return render_template("candidates.html", job=job_info, candidates=ranked_candidates)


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
            if getattr(job, "title", "") and job.title.startswith("CV -"):
                flash("Bu başvurulabilir bir iş ilanı değil.")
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

            # CV'yi CV depolama kaydından al.
            cv_job_title = f"CV - {user_id}"
            cv_job = db.query(JobModel).filter(JobModel.title == cv_job_title).first()
            cv_application = (
                db.query(ApplicationModel)
                .filter(
                    ApplicationModel.user_id == user_id,
                    ApplicationModel.job_id == cv_job.id,
                )
                .first()
            ) if cv_job is not None else None

            if cv_application is None or not cv_application.resume_text:
                flash("Lütfen önce CV yükleyin")
                return redirect(url_for("jobs"))

            new_row = ApplicationModel(
                user_id=user_id,
                job_id=job_id,
                resume_text=cv_application.resume_text,
                match_score=None,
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

        # Login olmuş kullanıcıysa CV'yi veritabanına kaydet (CV ayrı tutulur).
        # Mevcut analiz mantığını bozmaz; DB kaydı başarısız olsa bile response dönmeye devam eder.
        if current_user.is_authenticated:
            total_match_score = None
            if isinstance(match_score, dict):
                total_match_score = match_score.get("total_match_score")

            try:
                db = db_module.SessionLocal()
                try:
                    user_id = int(current_user.get_id())

                    # CV'yi her kullanıcı için tek bir "CV job'u" altında saklıyoruz.
                    # Böylece aynı kullanıcı tekrar CV yüklediğinde Application kaydı güncellenir.
                    cv_job_title = f"CV - {user_id}"
                    cv_job = db.query(JobModel).filter(JobModel.title == cv_job_title).first()
                    if cv_job is None:
                        cv_job = JobModel(title=cv_job_title, description="CV depolama")
                        db.add(cv_job)
                        db.flush()  # job.id'yi almak için

                    existing_cv = (
                        db.query(ApplicationModel)
                        .filter(
                            ApplicationModel.user_id == user_id,
                            ApplicationModel.job_id == cv_job.id,
                        )
                        .all()
                    )

                    if not existing_cv:
                        application = ApplicationModel(
                            user_id=user_id,
                            job_id=cv_job.id,
                            resume_text=resume_text,
                            match_score=total_match_score,
                        )
                        db.add(application)
                    else:
                        # İlk kaydı güncelle, varsa diğerlerini temizle.
                        existing_cv[0].resume_text = resume_text
                        existing_cv[0].match_score = total_match_score
                        for extra_app in existing_cv[1:]:
                            db.delete(extra_app)

                    db.commit()
                    flash("CV başarıyla kaydedildi")
                    logger.info("CV saved/updated in database.")
                finally:
                    db.close()
            except Exception as db_err:
                logger.error(f"DB save failed (ignored): {db_err}")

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

            # Login olmuş kullanıcı varsa interview analiz sonucunu veritabanına kaydet.
            # Mevcut analiz mantığını değiştirmiyoruz; sadece saklıyoruz.
            if current_user.is_authenticated:
                try:
                    transcript = ""
                    summary = ""
                    traits = None
                    score = None

                    if isinstance(response, dict):
                        transcript = response.get("transcript") or ""
                        summary = response.get("summary") or ""
                        traits = response.get("traits")

                        # Basit bir score: trait sayısı + summary uzunluğuna göre normalize.
                        trait_bonus = 0
                        if isinstance(traits, dict):
                            trait_bonus = min(60, len(traits) * 20)

                        summary_bonus = min(40, int(len(summary) / 200) * 10)
                        score = float(trait_bonus + summary_bonus)

                    db = db_module.SessionLocal()
                    try:
                        user_id = int(current_user.get_id())

                        interview_row = InterviewResultModel(
                            user_id=user_id,
                            transcript=transcript,
                            summary=summary,
                            score=score,
                        )
                        db.add(interview_row)
                        db.commit()
                        logger.info("InterviewResult saved to database.")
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
