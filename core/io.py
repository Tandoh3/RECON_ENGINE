"""Shared file reading and cleaning helpers used by every recon widget."""
import io
import re

import polars as pl


def decode(raw: bytes, encodings=("utf-8-sig", "cp1252")) -> str:
    for enc in encodings:
        try:
            return raw.decode(enc).lstrip("﻿")
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def sniff_separator(line: str, candidates=(",", "|", ";", "\t")) -> str:
    return max(candidates, key=line.count)


def clean_names(df: pl.DataFrame) -> pl.DataFrame:
    """Strip stray spaces and quotes from column names."""
    return df.rename({c: c.strip().strip('"').strip() for c in df.columns})


def read_table(raw: bytes, name: str) -> pl.DataFrame:
    """Read a CSV / TXT / XLSX file with a header row, every column as text."""
    if name.lower().endswith((".xlsx", ".xls")):
        df = pl.read_excel(io.BytesIO(raw), infer_schema_length=0)
    else:
        text = decode(raw)
        sep = sniff_separator(text.split("\n", 1)[0])
        df = pl.read_csv(io.StringIO(text), separator=sep, infer_schema=False)
    return clean_names(df)


def drop_empty_rows(df: pl.DataFrame) -> pl.DataFrame:
    """Remove rows where every column is empty or whitespace."""
    return df.filter(
        ~pl.all_horizontal(pl.all().cast(pl.String).str.strip_chars().fill_null("") == "")
    )


def to_amount(col: str, ignore_sign: bool = True) -> pl.Expr:
    """'1,234.50' -> 1234.5 ; non-numbers -> null"""
    a = (pl.col(col).cast(pl.String).str.replace_all(r"[,\s]", "")
         .cast(pl.Float64, strict=False))
    return a.abs() if ignore_sign else a


def to_int_key(col: str) -> pl.Expr:
    """'94182605230.0' -> 94182605230 (Int64); non-numbers -> null"""
    return (pl.col(col).cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
            .cast(pl.Int64, strict=False))


def to_text_key(col: str) -> pl.Expr:
    """Uppercase, trimmed text key; blank -> null"""
    s = pl.col(col).cast(pl.String).str.strip_chars().str.to_uppercase()
    return pl.when(s == "").then(None).otherwise(s)


COMMON_DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M", "%Y-%m-%d", "%d/%m/%Y", "%Y%m%d",
]


def parse_datetime(df: pl.DataFrame, col: str, formats=COMMON_DATE_FORMATS) -> pl.Expr:
    if df.schema[col].is_temporal():
        return pl.col(col).cast(pl.Datetime)
    s = pl.col(col).cast(pl.String).str.strip_chars().str.replace(r"\.\d+$", "")
    return pl.coalesce([s.str.strptime(pl.Datetime, f, strict=False) for f in formats])


def snake(name: str) -> str:
    return re.sub(r"\s+", "_", name.strip().upper())
