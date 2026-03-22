"""
Database layer.

Bu modül sadece modelleri ve DB init fonksiyonunu içerir.
Mevcut endpoint akışlarına dokunmaz; sadece tabloları oluşturur.
"""

from .db import init_db

__all__ = ["init_db"]

