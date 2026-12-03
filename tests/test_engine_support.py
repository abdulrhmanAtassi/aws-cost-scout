"""pricing/engine_support.py: version parsing and the support calendar."""

from datetime import date

from aws_cost_scout.pricing.engine_support import major_version, status, vcpu_from_class

D = date(2026, 12, 2)


def test_major_version_parsing():
    assert major_version("mysql", "8.0.35") == "8.0"
    assert major_version("postgres", "15.4") == "15"
    assert major_version("aurora-mysql", "8.0.mysql_aurora.3.08.0") == "3"
    assert major_version("aurora-mysql", "5.7.mysql_aurora.2.11.5") == "2"
    assert major_version("aurora-postgresql", "16.4") == "16"
    assert major_version("mariadb", "10.11.6") is None


def test_mysql_80_is_in_extended_support_year_1():
    st = status("mysql", "8.0.35", on=D)
    assert st.state == "extended" and st.end_standard == date(2026, 7, 31)


def test_aurora_mysql_2_reached_year_3_on_1_dec_2026():
    assert status("aurora-mysql", "5.7.mysql_aurora.2.11.5", on=date(2026, 11, 30)).state == "extended"
    assert status("aurora-mysql", "5.7.mysql_aurora.2.11.5", on=D).end_standard == date(2024, 10, 31)


def test_postgres_14_is_upcoming_and_15_is_standard():
    st = status("postgres", "14.12", on=D)
    assert st.state == "upcoming" and st.days_left == 88
    assert status("postgres", "15.4", on=D).state == "standard"


def test_postgres_11_after_end_of_extended_support():
    assert status("postgres", "11.22", on=date(2027, 4, 1)).state == "ended"


def test_unknown_engine():
    assert status("mariadb", "10.11.6", on=D).state == "unknown"


def test_vcpu_from_class():
    assert vcpu_from_class("db.t3.micro") == 2
    assert vcpu_from_class("db.r6g.xlarge") == 4
    assert vcpu_from_class("db.m5.4xlarge") == 16
