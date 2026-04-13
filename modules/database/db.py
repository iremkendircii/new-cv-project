import os
from typing import Optional

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


SessionLocal: Optional[sessionmaker] = None
engine = None


def init_db(app, db_path: Optional[str] = None) -> None:
    """
    SQLite + SQLAlchemy için DB init eder ve modellerin tablolarını oluşturur.

    Mevcut endpoint mantığına dokunmaz; sadece uygulama açılışında
    tabloların var olmasını garanti eder.
    """
    global SessionLocal, engine

    # projenin kök dizinini baz alıyoruz (app.py halihazırda os.getcwd() kullanıyor)
    if db_path is None:
        db_path = os.path.join(os.getcwd(), "data", "app.sqlite3")

    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    db_uri = f"sqlite:///{db_path}"
    # check_same_thread=False: Flask dev server/iş parçacıkları için pratik uyumluluk
    engine = create_engine(db_uri, connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # Modeller import edilmeden Base.metadata boş kalabilir.
    from . import models  # noqa: F401

    Base.metadata.create_all(bind=engine)

    # Geriye dönük uyumluluk: mevcut sqlite tablolara yeni kolonlar ekle.
    # create_all varolan şemayı otomatik ALTER etmez.
    _ensure_sqlite_columns(engine)

    # İleride kullanımlar için saklıyoruz.
    app.config["DB_PATH"] = db_path
    app.config["SQLALCHEMY_DATABASE_URI"] = db_uri


def _ensure_sqlite_columns(engine) -> None:
    """
    SQLite'ta mevcut tablolara kolon ekler (varsa dokunmaz).
    Bu sayede app her adımda çalışır kalır.
    """
    with engine.connect() as conn:
        for table_name, columns in [
            (
                "applications",
                [
                    ("interview_score", "FLOAT"),
                    ("overall_score", "FLOAT"),
                ],
            ),
            (
                "interview_results",
                [
                    ("communication_score", "FLOAT"),
                    ("confidence_score", "FLOAT"),
                    ("technical_score", "FLOAT"),
                    ("english_level", "VARCHAR(3)"),
                    ("strengths", "TEXT"),
                    ("weaknesses", "TEXT"),
                ],
            ),
        ]:
            existing = set()
            result = conn.execute(text(f"PRAGMA table_info({table_name})"))
            for row in result.mappings().all():
                existing.add(row.get("name"))

            for col_name, col_type in columns:
                if col_name in existing:
                    continue
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"))

