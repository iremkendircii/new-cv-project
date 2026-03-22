import os
from typing import Optional

from sqlalchemy import create_engine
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

    # İleride kullanımlar için saklıyoruz.
    app.config["DB_PATH"] = db_path
    app.config["SQLALCHEMY_DATABASE_URI"] = db_uri

