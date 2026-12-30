"""The Workday adapter on tests/pages/workday, served as an Acme tenant's career site."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from atsfill import core
from atsfill.adapters import workday as workday_module
from atsfill.adapters.workday import Workday
from atsfill.core import browser, commands, matching
from atsfill.core.adapter import Blocked, NotTaken, Refused, SignUpDetails, Unsupported
from atsfill.core.results import AnyOf, FieldType, Is, Status
from tests import testuser

PAGES = Path(__file__).parent / "pages/workday"
SITE = "https://acme.wd5.myworkdayjobs.com/en-US/Careers"
JOB = f"{SITE}/job/London-UK/Engineer_R123-1"
SHARED = "https://wd3.myworkdaysite.com/recruiting/acme/Careers/job/Sydney/Engineer_R123-1"


class Profiles:
    """A request carrying cookies for some hosts, answering `userprofile` for the signed-in ones."""

    def __init__(self, hosts: list[str], signed_in: set[str]) -> None:
        self.hosts, self.signed_in, self.asked = hosts, signed_in, []

    def storage_state(self) -> dict:
        return {"cookies": [{"domain": h} for h in self.hosts]}

    def get(self, url: str):
        self.asked.append(url)
        signed_in = any(f"//{h}/" in url for h in self.signed_in)
        return SimpleNamespace(ok=True, json=lambda: {"emailAddress": "a@x"} if signed_in else {})


APPLY = f"{JOB}/apply/applyManually"
# The fixture page renders in one go, its slowest reply 300 ms after the press: no settle a
# real tenant's sections need, each some seconds apart. The poll stays under the 500 ms the
# page takes to post a definition, so a fill still meets its reply late.
SETTLE_MS = 200
STEP_POLL_MS = 100


@pytest.fixture(autouse=True)
def settle(monkeypatch) -> None:
    monkeypatch.setattr(workday_module, "SETTLE_MS", SETTLE_MS)
    monkeypatch.setattr(workday_module, "STEP_POLL_MS", STEP_POLL_MS)


DEFINITION_MS = 1_000
API = {
    "/wday/cxs/acme/Careers/job/Engineer_R123-1": "job.json",
    "/applyflowpages": "applyflowpages.json",
    "/questionnaire/qn1": "questionnaire.json",
    "/jobapplication/acme/values/phone/countryCodes": "countryCodes.json",
    "/jobapplication/acme/values/educations/degrees": "degrees.json",
    "/jobapplication/acme/schools": "schools.json",
}


def serve(route) -> None:
    path = route.request.url.split("?")[0]
    if path.endswith("/definition"):  # the reply comes once the next answer is given
        route.request.frame.page.wait_for_timeout(DEFINITION_MS)
        route.fulfill(path=PAGES / "questionnaire.json", content_type="application/json")
        return
    if json_file := next((f for end, f in API.items() if path.endswith(end)), None):
        route.fulfill(path=PAGES / json_file, content_type="application/json")
        return
    if path.endswith("/apply/applyManually"):
        route.fulfill(path=PAGES / "apply.html")
        return
    email = route.request.post_data or ""
    if path.endswith("/register") and email == "ada@example.com":
        route.fulfill(status=303, headers={"location": path.replace("/register", "/login")})
    elif path.endswith("/register") and email.endswith("@verify.example"):
        warning = path.replace("/register", "/login/warning?redirect=%2FCareers%2FuserHome")
        route.fulfill(status=303, headers={"location": warning})
    elif path.endswith("/login"):
        route.fulfill(path=PAGES / "login.html")
    else:
        route.fulfill(body="<!doctype html><title>Acme Careers</title>", content_type="text/html")


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    with browser.open_page(tmp_path_factory.mktemp("data"), seconds=600) as page:
        page.context.route("https://acme.wd5.myworkdayjobs.com/**", serve)
        yield page


@pytest.fixture
def workday(page, monkeypatch) -> Workday:
    monkeypatch.setattr(workday_module, "PRESS_TIMEOUT_MS", 1_000)
    page.context.clear_cookies()
    adapter = Workday()
    page.goto(adapter.login_url(adapter.account_scope(JOB)))
    return adapter


def test_every_url_of_a_posting_has_one_key_and_the_tenant_as_scope():
    adapter = Workday()
    urls = [JOB, f"{JOB}/apply/applyManually", JOB.replace("/en-US", "")]
    assert {adapter.posting(u) for u in urls} == {
        "https://acme.wd5.myworkdayjobs.com/Careers/details/Engineer_R123-1"
    }
    assert (
        adapter.posting(SHARED)
        == "https://acme.wd3.myworkdayjobs.com/Careers/details/Engineer_R123-1"
    )
    assert {adapter.account_scope(u) for u in [*urls, SHARED]} == {"acme"}
    assert adapter.detect(JOB, None) and adapter.detect(SHARED, None)
    assert not adapter.detect(SITE, None)  # the site's search, not a posting


def test_the_login_page_is_the_last_postings_site():
    adapter = Workday()
    adapter.account_scope(SHARED)
    assert (
        adapter.login_url("acme") == "https://wd3.myworkdaysite.com/recruiting/acme/Careers/login"
    )


def signed_in(page) -> bool:
    return page.url == "https://acme.wd5.myworkdayjobs.com/Careers" and any(
        c["name"] == "PLAY_SESSION" for c in page.context.cookies()
    )


def test_signed_in_asks_the_tenants_hosts_from_the_session():
    adapter = Workday()
    hosts = [".acme.wd5.myworkdayjobs.com", "other.wd5.myworkdayjobs.com", "wd3.myworkdaysite.com"]
    request = Profiles(hosts, signed_in={"wd3.myworkdaysite.com"})
    assert adapter.signed_in(request, "acme")  # ty: ignore[invalid-argument-type]
    assert request.asked == [
        "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/x/userprofile",
        "https://wd3.myworkdaysite.com/wday/cxs/acme/x/userprofile",
    ]  # never another tenant's host
    assert not adapter.signed_in(Profiles(hosts, set()), "acme")  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(("status", "expected"), [(401, False), (429, None), (503, None)])
def test_profile_error_status(monkeypatch, status, expected):
    request = Profiles(["acme.wd5.myworkdayjobs.com"], set())
    monkeypatch.setattr(request, "get", lambda url: SimpleNamespace(ok=False, status=status))
    assert Workday().signed_in(request, "acme") is expected  # ty: ignore[invalid-argument-type]


def test_read_reuses_the_saved_login_after_a_rate_limited_profile(page, tmp_path, monkeypatch):
    @contextmanager
    def open_page(data, session, *args):
        with page.context.browser.new_context(storage_state=session) as context:
            context.route("https://acme.wd5.myworkdayjobs.com/**", serve)
            yield context.new_page()

    # APIRequestContext requests do not go through the page's routes.
    limited = False

    def profile(request, url):
        assert url == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/x/userprofile"
        cookies = request.storage_state()["cookies"]
        assert any(c["name"] == "PLAY_SESSION" and c["value"] == "ok" for c in cookies)
        if limited:
            return SimpleNamespace(ok=False, status=429)
        return SimpleNamespace(ok=True, json=lambda: {"emailAddress": "ada@example.com"})

    monkeypatch.setattr(commands, "open_page", open_page)
    monkeypatch.setattr(browser.Request, "get", profile)
    report = core.login(
        "workday", url=JOB, email="ada@example.com", password="Right-123!", data_dir=tmp_path
    )
    assert report.session == "signed_in", report.reason
    limited = True
    result = core.read(JOB, data_dir=tmp_path)
    assert result.status is Status.BLOCKED
    assert result.reason.startswith("session_unknown:")
    limited = False
    result = core.read(JOB, data_dir=tmp_path)
    assert result.status is Status.READY, result.reason
    assert result.fields


def test_sign_in_through_the_overlay(workday, page):
    workday.sign_in(page, "ada@example.com", "Right-123!")
    assert signed_in(page)


def test_the_email_form_behind_social_accounts(workday, page):
    page.goto(f"{page.url}?social")
    workday.sign_in(page, "ada@example.com", "Right-123!")
    assert signed_in(page)


def test_a_wrong_password_is_refused(workday, page):
    with pytest.raises(Refused, match="^wrong_password"):
        workday.sign_in(page, "ada@example.com", "Wrong-123!")


def test_an_account_not_verified_yet_blocks(workday, page):
    with pytest.raises(Blocked, match="^email_link"):
        workday.sign_in(page, "unverified@example.com", "Right-123!")


def test_sign_up(workday, page):
    workday.sign_up(page, "new@example.com", "Right-123!", SignUpDetails())
    assert signed_in(page)


@pytest.mark.parametrize(
    ("email", "password", "error", "reason"),
    [
        ("new@example.com", "short", Refused, "password_rule"),
        ("ada@example.com", "Right-123!", Refused, "email_in_use"),
        ("new@verify.example", "Right-123!", Blocked, "email_link"),
    ],
)
def test_what_sign_up_is_told(workday, page, email, password, error, reason):
    with pytest.raises(error, match=f"^{reason}"):
        workday.sign_up(page, email, password, SignUpDetails())


@pytest.fixture
def opened(page) -> tuple[Workday, list]:
    """A fresh draft: the read stops at My Information, which does not save empty."""
    page.goto(JOB)
    page.evaluate("sessionStorage.clear()")
    adapter = Workday()
    return adapter, adapter.browser_read(page)


@pytest.fixture
def resume(tmp_path) -> str:
    path = tmp_path / "CV Ada.pdf"
    path.write_bytes(b"%PDF-1.4")
    return str(path)


ANSWERS = {
    "name--legalName--firstName": "Ada",
    "name--preferredCheck": "No",
    "previousWorker--candidateIsPreviousWorker": "No",
    "source--source": "Job Fair (Acme)",  # in the list, not found by a search
    "phoneNumber--phoneNumber": "+44 1234 567890",
    "primaryQuestionnaire--q1": "Yes",
    "primaryQuestionnaire--q2": ["English", "French"],
    "primaryQuestionnaire--q3": "Because.",
    "primaryQuestionnaire--q4": "2026-11-02",
    "workExperience--jobTitle": "Engineer",
    "workExperience--companyName": "Initech",
    "workExperience--currentlyWorkHere": "Yes",
    "workExperience--startDate": "03/2021",
    "education--school": "University of Acme",
    "education--degree": "Master's Degree",
}


def test_a_fresh_draft_lists_the_pages_up_to_the_first_it_cannot_save(opened):
    _, fields = opened
    by_id = {f.id: f for f in fields}
    assert list(by_id)[:7] == [
        "country--country",
        "name--legalName--firstName",
        "name--preferredCheck",
        "previousWorker--candidateIsPreviousWorker",
        "source--source",
        "phoneNumber--countryPhoneCode",
        "phoneNumber--phoneNumber",
    ]
    assert by_id["country--country"].options == ["United Kingdom", "United States of America"]
    country = by_id["country--country"]
    assert country.required and country.default == "United Kingdom" and country.prefilled is None
    assert by_id["name--preferredCheck"].options == ["Yes", "No"]
    assert by_id["previousWorker--candidateIsPreviousWorker"].type is FieldType.CHOICE
    assert by_id["source--source"].type is FieldType.CHOICE
    assert by_id["source--source"].options == [
        "LinkedIn",
        "Indeed",
        "Linked Jobs",
        "Job Fair (Acme)",
        "Corporate Website",
        "Employee Referral",
    ]
    code = by_id["phoneNumber--countryPhoneCode"]
    assert code.options == ["United Kingdom (+44)", "United States of America (+1)"]  # the API's
    assert code.type is FieldType.CHOICE and code.prefilled is None
    assert by_id["phoneNumber--phoneNumber"].type is FieldType.PHONE
    assert by_id["resumeAttachments--attachments"].required  # from the apply flow's sections
    entry = [i for i in by_id if i.startswith("workExperience--")]
    assert entry == [
        "workExperience--jobTitle",
        "workExperience--companyName",
        "workExperience--location",
        "workExperience--currentlyWorkHere",
        "workExperience--startDate",
        "workExperience--endDate",
    ]  # the first entry; Role Description is hidden
    assert by_id["workExperience--jobTitle"].required
    assert not by_id["workExperience--location"].required  # shown, not required
    assert by_id["workExperience--startDate"].label == "Work Experience: From (MM/YYYY)"
    end = by_id["workExperience--endDate"]
    assert end.shown_when == Is("workExperience--currentlyWorkHere", ["No"])
    assert by_id["workExperience--currentlyWorkHere"].default == "No"  # shows the end date
    school = by_id["education--school"]  # the tenant lists schools
    assert school.type is FieldType.TYPEAHEAD and not school.required  # Education is optional
    assert by_id["education--degree"].options == ["Bachelor's Degree", "Master's Degree"]
    assert by_id["skills--skills"].type is FieldType.TYPEAHEAD
    assert by_id["myExperience--Websites"].unfillable == (
        "unsupported_flow: experience_entries: Websites is a list of entries"
    )
    assert not any("Languages" in i or "Certification" in i for i in by_id)  # hidden; a part
    assert by_id["primaryQuestionnaire--q2"].type is FieldType.MULTI_CHOICE
    assert by_id["primaryQuestionnaire--q4"].type is FieldType.DATE
    follow_up = by_id["primaryQuestionnaire--q5"]
    assert follow_up.label == "Which visa do you need?"
    assert follow_up.shown_when == Is("primaryQuestionnaire--q1", ["No"])
    assert by_id["primaryQuestionnaire--q6"].label == "Years of experience (a number)"
    assert "personalInfoPerson--gender" not in by_id  # behind pages that do not save yet


def read_again(page) -> tuple[Workday, list]:
    page.goto(JOB)
    adapter = Workday()
    return adapter, adapter.browser_read(page)


def test_the_pages_a_read_did_not_reach_are_read_once_those_before_them_are_saved(
    opened, page, resume
):
    adapter, fields = opened
    linked_in = "socialNetworkAccounts--linkedInAccount"
    assert linked_in not in {f.id for f in fields}
    with pytest.raises(
        NotTaken,
        match="^My Experience shows fields the read did not: LinkedIn Profile; read again$",
    ):
        adapter.fill(page, ANSWERS | {"resumeAttachments--attachments": resume})
    adapter, fields = read_again(page)
    assert {f.id: f for f in fields}[linked_in].type is FieldType.TEXT
    with pytest.raises(
        NotTaken,
        match="^Voluntary Disclosures shows fields the read did not: Gender, I Agree; read again$",
    ):
        adapter.fill(page, ANSWERS | {"resumeAttachments--attachments": resume})
    adapter, fields = read_again(page)
    by_id = {f.id: f for f in fields}
    assert by_id["personalInfoPerson--gender"].options == ["Female", "Male", "Not declared"]
    consent = by_id["termsAndConditions--acceptTermsAndAgreements"]
    assert consent.required
    assert consent.notice == "Acme collects what you provide to review your application."
    assert by_id["personalInfoPerson--gender"].notice is None
    answers = ANSWERS | {
        linked_in: "https://example.com/ada",
        "resumeAttachments--attachments": resume,
        "personalInfoPerson--gender": "Not declared",
        "termsAndConditions--acceptTermsAndAgreements": "Yes",
    }
    adapter.fill(page, answers)
    assert (
        page.locator("[data-automation-id=progressBarActiveStep]").inner_text().endswith("Review")
    )
    read_back = adapter.read_back(page)
    checks = matching.check(fields, answers, read_back)
    assert [(c.field_id, c.read_back) for c in checks if not c.match] == []
    assert read_back["resumeAttachments--attachments"] == "CV Ada.pdf"  # the draft's is deleted
    assert read_back["phoneNumber--phoneNumber"] == "+44 1234567890"  # typed without the code
    assert read_back["country--country"] == "United Kingdom"  # unanswered, as the draft holds it


def test_another_country_renders_fields_the_read_did_not(opened, page):
    adapter, _ = opened
    answers = {"country--country": "United States of America"}
    with pytest.raises(Unsupported, match="^unsupported_flow: other_country: .*: State$"):
        adapter.fill(page, answers)


def test_a_follow_up_an_answer_opens_on_my_information_is_named(opened, page):
    adapter, _ = opened
    with pytest.raises(
        Unsupported, match="^unhandled_rendering: an answer showed What's their name., not listed"
    ):
        adapter.fill(page, {"source--source": "Employee Referral"})


def test_an_optional_follow_up_on_my_information_stops_the_fill(opened, page):
    adapter, _ = opened
    with pytest.raises(
        Unsupported,
        match="^unhandled_rendering: an answer showed What was your employee ID., not listed$",
    ):
        adapter.fill(page, {"previousWorker--candidateIsPreviousWorker": "Yes"})


def test_a_field_that_stays_unlisted_after_the_read_is_not_read_again(opened, page, resume):
    adapter, _ = opened
    answers = ANSWERS | {
        "resumeAttachments--attachments": resume,
        "primaryQuestionnaire--q1": "No",
    }
    with pytest.raises(NotTaken, match="^My Experience .* read again$"):
        adapter.fill(page, answers)
    adapter, _ = read_again(page)
    with pytest.raises(NotTaken, match="^Application Questions .* read again$"):
        adapter.fill(page, answers)  # the read stopped before this page
    adapter, _ = read_again(page)
    with pytest.raises(
        Unsupported, match="^unhandled_rendering: an answer showed Anything else., not listed$"
    ):
        adapter.fill(page, answers)


def test_a_page_behind_the_consent_no_draft_keeps_is_listed_by_the_fill(opened, page, resume):
    adapter, _ = opened
    page.evaluate("sessionStorage.setItem('self-identify', '1')")
    answers = ANSWERS | {"resumeAttachments--attachments": resume}
    with pytest.raises(NotTaken, match="^My Experience .* read again$"):
        adapter.fill(page, answers)
    adapter, _ = read_again(page)
    with pytest.raises(NotTaken, match="^Voluntary Disclosures .* read again$"):
        adapter.fill(page, answers)
    adapter, _ = read_again(page)  # stops on the disclosures, their gender empty yet
    answers |= {
        "personalInfoPerson--gender": "Not declared",
        "termsAndConditions--acceptTermsAndAgreements": "Yes",
    }
    with pytest.raises(NotTaken, match="^Self Identify .* read again$"):
        adapter.fill(page, answers)
    adapter, fields = read_again(page)  # the gender saved, the tick gone: it stops there again
    assert not any(f.id.startswith("selfIdentified") for f in fields)
    adapter.fill(page, answers)
    assert (
        page.locator("[data-automation-id=progressBarActiveStep]")
        .inner_text()
        .endswith("Self Identify")
    )
    new = {f.id: f for f in adapter.revealed(page)}
    assert list(new) == [
        "selfIdentifiedDisabilityData--disabilityForm",
        "selfIdentifiedDisabilityData--name",
        "selfIdentifiedDisabilityData--employeeId",
        "selfIdentifiedDisabilityData--dateSignedOn",
        "selfIdentifiedDisabilityData--disabilityStatus",
    ]
    assert new["selfIdentifiedDisabilityData--disabilityForm"].prefilled == "English"
    assert new["selfIdentifiedDisabilityData--dateSignedOn"].type is FieldType.DATE
    assert new["selfIdentifiedDisabilityData--disabilityStatus"].required
    adapter.fill(
        page,
        {
            "selfIdentifiedDisabilityData--name": "Ada",
            "selfIdentifiedDisabilityData--dateSignedOn": "2026-11-02",
            "selfIdentifiedDisabilityData--disabilityStatus": ["I do not want to answer"],
        },
    )
    assert (
        page.locator("[data-automation-id=progressBarActiveStep]").inner_text().endswith("Review")
    )
    assert adapter.revealed(page) == []
    read_back = adapter.read_back(page)
    assert read_back["selfIdentifiedDisabilityData--name"] == "Ada"
    assert read_back["personalInfoPerson--gender"] == "Not declared"


def test_a_follow_up_of_a_follow_up_holds_on_its_parent_s_answers():
    yes_no = "Multiple Choice - Single Select"
    items = [
        {"id": "a", "body": "Held a public office?", "required": True,
         "type": {"descriptor": yes_no},
         "possibleAnswers": [{"answerText": "Yes", "branchingQuestion": {"id": "b"}},
                             {"answerText": "No", "branchingQuestion": {"id": "d"}}]},
        {"id": "b", "body": "<p>In the last two years?</p>", "required": True,
         "type": {"descriptor": yes_no},
         "possibleAnswers": [{"answerText": "Yes", "branchingQuestion": {"id": "c"}},
                             {"answerText": "No", "branchingQuestion": {"id": "c"}}]},
        {"id": "c", "body": "Which one?", "required": True, "type": {"descriptor": "Text"}},
        {"id": "d", "body": "Since when?", "required": False, "type": {"descriptor": "Text"}},
        {"id": "e", "body": "Ever abroad?", "required": False, "type": {"descriptor": yes_no},
         "possibleAnswers": [{"answerText": "Yes", "branchingQuestion": {"id": "d"}}]},
    ]  # fmt: skip
    fields = {f.id: f for f in workday_module._questions("primary", items)}
    b, c = fields["primaryQuestionnaire--b"], fields["primaryQuestionnaire--c"]
    assert b.label == "In the last two years?" and c.label == "Which one?"
    assert b.shown_when == Is("primaryQuestionnaire--a", ["Yes"])
    assert c.shown_when == Is("primaryQuestionnaire--b", ["Yes", "No"])
    assert fields["primaryQuestionnaire--d"].shown_when == AnyOf(
        [Is("primaryQuestionnaire--a", ["No"]), Is("primaryQuestionnaire--e", ["Yes"])]
    )
    assert b.required and c.required  # whenever shown
    answers = testuser.answers(list(fields.values()), Path("cv.pdf"))
    assert answers["primaryQuestionnaire--a"] == "Yes"
    assert "primaryQuestionnaire--c" in answers  # shown through b
