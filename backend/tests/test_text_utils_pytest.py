"""Tests for Bulgarian transliteration, file and folder names, and run log tails."""

import pytest

from utils.text import (
    DOWNLOAD_NAME_MAX_LENGTH,
    LOG_CUT_MARKER,
    download_filename,
    is_valid_folder_name,
    keep_log_tail,
    numbered_folder_name,
    sanitize_filename_part,
    task_folder_name,
    transliterate_bulgarian,
)


def test_transliterates_bulgarian():
    assert transliterate_bulgarian("Щастие Юли") == "shtastie yuli"


@pytest.mark.parametrize(
    ("title", "folder"),
    [
        ("Image Classification", "image-classification"),
        ("Класификация на изображения", "klasifikatsiya-na-izobrazheniya"),
        ("  Task #1: Spam / Ham!  ", "task-1-spam-ham"),
        ("a" * 60, "a" * 40),
        ("!!!", "task"),
        ("Models", "task"),
    ],
)
def test_folder_name_from_title(title, folder):
    assert task_folder_name(title) == folder
    assert is_valid_folder_name(folder)


def test_folder_name_is_trimmed_without_a_trailing_hyphen():
    name = task_folder_name("x" * 39 + " yz")
    assert name == "x" * 39


@pytest.mark.parametrize(
    "name", ["", "Upper", "two--dashes", "-lead", "models", "datasets", "a" * 41]
)
def test_invalid_folder_names(name):
    assert not is_valid_folder_name(name)


def test_numbered_folder_name_stays_within_the_limit():
    assert numbered_folder_name("spam-filter", 2) == "spam-filter-2"
    assert numbered_folder_name("a" * 40, 12) == "a" * 37 + "-12"
    assert numbered_folder_name("a" * 37 + "-bc", 2) == "a" * 37 + "-2"
    assert is_valid_folder_name(numbered_folder_name("x" * 40, 99))


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("train.csv", "train.csv"),
        ("data.tar.gz", "data.tar.gz"),
        ("README", "README"),
        (".env", "env"),
        ("Данни за обучение.csv", "Danni_za_obuchenie.csv"),
        ("Ъгъл Щ.csv", "Agal_Sht.csv"),
        ("../../etc/passwd", "etc_passwd"),
        ("a/b\\c.csv", "a_bc.csv"),
        ("..", "download"),
        ("a\r\nb.csv", "a_b.csv"),
        ('x"; y\x00\x07.csv', "x_y.csv"),
        ("", "download"),
        ("-.csv", "download.csv"),
    ],
)
def test_download_filename_keeps_the_extension_and_drops_unsafe_characters(name, safe):
    assert download_filename(name) == safe


def test_download_filename_is_bounded_and_keeps_the_extension():
    safe = download_filename("a" * 400 + ".parquet")
    assert len(safe) == DOWNLOAD_NAME_MAX_LENGTH
    assert safe.endswith("a.parquet")


def test_sanitize_filename_part_transliterates_bulgarian_and_keeps_case():
    assert sanitize_filename_part("Иван Петров") == "Ivan_Petrov"
    assert sanitize_filename_part("Ъгъл / Spam.v2") == "Agal_Spam_v2"
    assert sanitize_filename_part("!!!") == "unnamed"


def test_keep_log_tail_keeps_the_end_and_says_so():
    tail = keep_log_tail("a" * 150 + "THE END", 100)
    assert len(tail) == 100
    assert tail.startswith(LOG_CUT_MARKER + "\n")
    assert tail.endswith("THE END")


def test_keep_log_tail_leaves_a_short_log_alone():
    assert keep_log_tail("short", 100) == "short"


def test_keep_log_tail_marks_a_log_whose_lines_were_dropped():
    assert keep_log_tail("last lines", 100, cut=True) == f"{LOG_CUT_MARKER}\nlast lines"


def test_keep_log_tail_is_idempotent():
    once = keep_log_tail("b" * 300, 120)
    assert keep_log_tail(once, 120) == once
    assert keep_log_tail(once, 120, cut=True) == once
