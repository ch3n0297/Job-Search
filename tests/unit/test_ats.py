"""classify：從職缺連結辨認徵才系統與代號。"""

import pytest

from jobapply.ats import classify

GH_HOSTS = [
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "job-boards.eu.greenhouse.io",
]


@pytest.mark.parametrize("host", GH_HOSTS)
def test_greenhouse_board_and_job(host):
    ref = classify(f"https://{host}/acme/jobs/4567")
    assert ref.system == "greenhouse"
    assert ref.host == host
    assert ref.board == "acme"
    assert ref.job_id == "4567"


@pytest.mark.parametrize("host", GH_HOSTS)
def test_greenhouse_embed(host):
    ref = classify(f"https://{host}/embed/job_app?for=acme&token=789")
    assert ref.system == "greenhouse"
    assert ref.board == "acme"
    assert ref.job_id == "789"


@pytest.mark.parametrize("host", GH_HOSTS)
def test_greenhouse_board_only(host):
    ref = classify(f"https://{host}/acme")
    assert ref.system == "greenhouse"
    assert ref.board == "acme"
    assert ref.job_id == ""


def test_greenhouse_gh_jid_on_any_host():
    ref = classify("https://careers.acme.example/jobs?gh_jid=123")
    assert ref.system == "greenhouse"
    assert ref.host == "careers.acme.example"
    assert ref.board == ""
    assert ref.job_id == "123"


@pytest.mark.parametrize("host", ["jobs.lever.co", "jobs.eu.lever.co"])
def test_lever(host):
    ref = classify(f"https://{host}/acme/abc-123")
    assert ref.system == "lever"
    assert ref.board == "acme"
    assert ref.job_id == "abc-123"


def test_lever_apply_suffix():
    ref = classify("https://jobs.lever.co/acme/abc-123/apply")
    assert ref.system == "lever"
    assert ref.board == "acme"
    assert ref.job_id == "abc-123"


def test_ashby():
    ref = classify("https://jobs.ashbyhq.com/acmerobotics/9f1e-22")
    assert ref.system == "ashby"
    assert ref.board == "acmerobotics"
    assert ref.job_id == "9f1e-22"


def test_ashby_application_suffix():
    ref = classify("https://jobs.ashbyhq.com/acmerobotics/9f1e-22/application")
    assert ref.system == "ashby"
    assert ref.job_id == "9f1e-22"


def test_ashby_board_is_url_decoded():
    ref = classify("https://jobs.ashbyhq.com/Acme%20Robotics/9f1e-22")
    assert ref.board == "Acme Robotics"


def test_workday_basic():
    ref = classify(
        "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/Software-Engineer_R123"
    )
    assert ref.system == "workday"
    assert ref.host == "acme.wd5.myworkdayjobs.com"
    assert ref.board == "acme"
    assert ref.site == "AcmeCareers"
    assert ref.job_id == "R123"


@pytest.mark.parametrize("locale", ["en-US", "en-us"])
def test_workday_locale_segment_dropped(locale):
    ref = classify(
        f"https://acme.wd103.myworkdayjobs.com/{locale}/AcmeCareers/job/Remote/Engineer_R123"
    )
    assert ref.system == "workday"
    assert ref.board == "acme"
    assert ref.site == "AcmeCareers"
    assert ref.job_id == "R123"


def test_workday_job_id_after_last_underscore():
    ref = classify(
        "https://acme.wd1.myworkdayjobs.com/AcmeCareers/job/Remote/Senior_Engineer_R-123"
    )
    assert ref.job_id == "R-123"


def test_workday_without_job_segment():
    ref = classify("https://acme.wd5.myworkdayjobs.com/AcmeCareers")
    assert ref.system == "workday"
    assert ref.board == "acme"
    assert ref.site == "AcmeCareers"
    assert ref.job_id == ""


def test_workday_myworkdaysite():
    ref = classify(
        "https://wd5.myworkdaysite.com/recruiting/acme/AcmeCareers/job/Remote/Engineer_R9"
    )
    assert ref.system == "workday"
    assert ref.board == "acme"
    assert ref.site == "AcmeCareers"
    assert ref.job_id == "R9"


def test_workday_myworkdaysite_with_locale():
    ref = classify(
        "https://wd5.myworkdaysite.com/en-US/recruiting/acme/AcmeCareers/job/Remote/Engineer_R9"
    )
    assert ref.system == "workday"
    assert ref.board == "acme"
    assert ref.site == "AcmeCareers"
    assert ref.job_id == "R9"


def test_oracle():
    ref = classify(
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/4321"
    )
    assert ref.system == "oracle"
    assert ref.site == "CX_1"
    assert ref.job_id == "4321"


def test_matching_host_with_unknown_path_keeps_system():
    ref = classify("https://jobs.lever.co/")
    assert ref.system == "lever"
    assert ref.board == ""
    assert ref.job_id == ""


@pytest.mark.parametrize(
    ("url", "system"),
    [
        ("https://acme.icims.com/jobs/1/x/job", "icims"),
        ("https://jobs.smartrecruiters.com/Acme/1", "smartrecruiters"),
        ("https://jobs.jobvite.com/acme/job/o1", "jobvite"),
        ("https://apply.workable.com/acme/j/1", "workable"),
        ("https://acme.taleo.net/careersection/jobdetail.ftl", "taleo"),
        ("https://career5.successfactors.com/career?company=acme", "successfactors"),
        ("https://jobs.sap.com/job/x/1", "successfactors"),
        ("https://acme.eightfold.ai/careers/job/1", "eightfold"),
        ("https://acme.bamboohr.com/careers/1", "bamboohr"),
        ("https://ats.rippling.com/acme/jobs/1", "rippling"),
        ("https://recruiting.ultipro.com/ACM1/JobBoard/1", "ukg"),
        ("https://acme.ukg.com/jobs/1", "ukg"),
        ("https://acme.applytojob.com/apply/1", "jazzhr"),
        ("https://acme.pinpointhq.com/en/postings/1", "pinpoint"),
        ("https://acme.avature.net/careers/JobDetail/1", "avature"),
        ("https://recruiting.paylocity.com/Recruiting/Jobs/Details/1", "paylocity"),
        ("https://acme.breezy.hr/p/1", "breezy"),
        ("https://acme.teamtailor.com/jobs/1", "teamtailor"),
    ],
)
def test_host_only_systems(url, system):
    ref = classify(url)
    assert ref.system == system
    assert ref.board == ""
    assert ref.site == ""
    assert ref.job_id == ""


def test_host_is_lowercased():
    ref = classify("https://Boards.Greenhouse.IO/acme/jobs/1")
    assert ref.host == "boards.greenhouse.io"
    assert ref.system == "greenhouse"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/?next=jobs.lever.co/acme/1",
        "https://notgreenhouse.io.example.com/acme/jobs/1",
        "https://example.com/?next=acme.icims.com/jobs/1",
        "https://example.com/acme.workable.com/j/1",
    ],
)
def test_matches_hostname_not_whole_url(url):
    assert classify(url).system == "unknown"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "http://",
        "https://[::1",
        "/just/a/path",
        "https://jobs.lever.co/acme\n/1",
        "\n",
        "https://" + "a" * 100_000,
    ],
)
def test_odd_input_never_raises(url):
    ref = classify(url)
    assert ref.host == ref.host.lower()
    if url in ("", "not a url", "http://", "https://[::1", "/just/a/path", "\n"):
        assert ref.system == "unknown"
