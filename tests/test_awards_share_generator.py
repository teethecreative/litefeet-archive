"""DCA share images must be generated using real, public nomination entries."""
import struct
from io import BytesIO
from zipfile import ZipFile

from dca_rebuild.models import DCANominee, DCANominationSubmission


def _dimensions(response):
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data[:8] == bytes.fromhex("89504e470d0a1a0a")
    return struct.unpack(">II", response.data[16:24])


def test_awards_generate_feed_and_story_in_light_and_dark(website):
    client = website.test_client()
    for fmt, dims in (("story", (1080, 1920)), ("post", (1080, 1350))):
        for theme in ("light", "dark"):
            response = client.get(f"/social/awards/{fmt}/{theme}/awards.png")
            assert _dimensions(response) == dims
    options = client.get("/social/awards/options.json")
    assert options.status_code == 200
    assert len(options.get_json()["categories"]) == 27
    assert client.get("/social/awards/story/purple/awards.png").status_code == 404


def test_category_and_nominee_graphics_are_from_published_edition(website, database):
    engine, factory, edition_id = database
    from dca_rebuild.phase9e import CategoryStage9E
    from dca_rebuild.models import DCACategory
    with factory.begin() as db:
        category = db.query(DCACategory).filter_by(edition_id=edition_id).first()
        cid = category.id
        nominee = DCANominee(edition_id=edition_id, category_id=cid, name="Public Example",
                             normalized_name="public example", moderation_status="approved")
        db.add(nominee)
        db.flush()
        nid = nominee.id
        db.add(DCANominationSubmission(edition_id=edition_id, nominee_id=nid,
                                       submitter_hash="one-supporter"))
    client = website.test_client()
    options = client.get("/social/awards/options.json").get_json()
    selected = next(x for x in options["categories"] if x["id"] == cid)
    assert any(x["id"] == nid and x["name"] == "Public Example" for x in selected["nominees"])
    assert _dimensions(client.get(f"/social/awards/story/dark/category.png?category={cid}")) == (1080, 1920)
    assert _dimensions(client.get(f"/social/awards/post/light/nominees.png?category={cid}")) == (1080, 1350)
    assert _dimensions(client.get(f"/social/awards/story/light/nominee.png?category={cid}&nominee={nid}")) == (1080, 1920)
    assert client.get("/social/awards/story/light/nominee.png?category=999999&nominee=1").status_code == 404
    assert client.get(f"/social/awards/story/light/nominee.png?category={cid}&nominee=999999").status_code == 404


def test_awards_page_uses_page_scoped_share_controls(website):
    html = website.test_client().get("/awards/dancers-choice/2026", follow_redirects=True).get_data(as_text=True)
    assert 'id="lfv-page-controls"' in html
    assert 'id="lfv-page-options"' in html
    assert 'id="lfv-awards-controls"' not in html
    assert 'value="dark"' in html
    assert 'value="light"' in html
    assert 'data-lfv-format="story"' in html
    assert 'data-lfv-format="post"' in html

def test_bundle_is_a_zip_of_generated_nominee_images(website, database):
    from dca_rebuild.models import DCACategory
    with database[1]() as db:
        category = db.query(DCACategory).filter_by(edition_id=database[2]).first()
        cid = category.id
    response = website.test_client().get(
        f"/social/awards/bundle.zip?format=story&theme=dark&scope=nominees&category={cid}"
    )
    assert response.status_code == 200
    assert response.mimetype == "application/zip"
    with ZipFile(BytesIO(response.data)) as archive:
        files = archive.namelist()
        assert files
        assert archive.read(files[0])[:8] == bytes.fromhex("89504e470d0a1a0a")


def test_single_nominee_supporter_reasons_are_opt_in_and_not_saved(website, database):
    from dca_rebuild.models import DCACategory
    with database[1].begin() as db:
        cat = db.query(DCACategory).filter_by(edition_id=database[2]).first()
        cid = cat.id
        nominee = DCANominee(edition_id=database[2], category_id=cid, name="Test Dancer",
                             normalized_name="test dancer", moderation_status="approved")
        db.add(nominee)
        db.flush()
        nid = nominee.id
    client = website.test_client()
    base = f"/social/awards/story/light/nominee.png?category={cid}&nominee={nid}"
    assert _dimensions(client.get(base + "&reason=creativity")) == (1080, 1920)
    assert _dimensions(client.post(base, data={
        "category":str(cid), "nominee":str(nid), "reason_mode":"custom",
        "reason_text":"I want to recognize their original style and dedication."
    })) == (1080, 1920)
    assert client.get(base + "&reason=custom").status_code == 400
    assert client.post(base, data={"category":str(cid), "nominee":str(nid),
        "reason_mode":"custom","reason_text":"x"*181}).status_code == 400
    html = client.get("/awards/dancers-choice/2026", follow_redirects=True).get_data(as_text=True)
    assert 'id="lfv-page-options"' in html
    assert 'id="lfv-awards-controls"' not in html


def test_options_are_available_when_nomination_edition_is_not_marked_public(website, database):
    from dca_rebuild.models import DCAEdition
    with database[1].begin() as db:
        edition = db.get(DCAEdition, database[2])
        edition.is_public = False
    response = website.test_client().get("/social/awards/options.json")
    assert response.status_code == 200
    assert len(response.get_json()["categories"]) == 27


def test_only_verified_previously_submitted_reasons_can_be_shared(website, database):
    from dca_rebuild.models import DCACategory
    from dca_rebuild.phase9e import NomineeQualificationReason9E
    with database[1].begin() as db:
        cat = db.query(DCACategory).filter_by(edition_id=database[2]).first()
        nominee = DCANominee(edition_id=database[2], category_id=cat.id,
                            name="Reason Test Dancer", normalized_name="reason test dancer",
                            moderation_status="approved")
        db.add(nominee)
        db.flush()
        nid = nominee.id
        cid = cat.id
        verified = NomineeQualificationReason9E(
            edition_id=database[2], nominee_id=nid,
            submitter_hash="verified-supporter",
            reason="They contributed original footwork and taught community workshops.",
            moderation_status="verified")
        pending = NomineeQualificationReason9E(
            edition_id=database[2], nominee_id=nid,
            submitter_hash="pending-supporter",
            reason="This is not approved to show publicly.",
            moderation_status="pending")
        db.add_all([verified, pending])
        db.flush()
        verified_id = verified.id
        pending_id = pending.id
    client = website.test_client()
    response = client.get("/social/awards/options.json")
    options = response.get_json()
    entry = next(n for c in options["categories"] if c["id"] == cid
                 for n in c["nominees"] if n["id"] == nid)
    assert len(entry["suggestions"]) == 1
    assert entry["suggestions"][0]["id"] == verified_id
    assert "footwork" in entry["suggestions"][0]["text"]
    url = f"/social/awards/story/light/nominee.png?category={cid}&nominee={nid}"
    assert _dimensions(client.get(url + f"&reason=verified-{verified_id}")) == (1080, 1920)
    assert client.get(url + f"&reason=verified-{pending_id}").status_code == 400


def test_share_modal_has_visible_page_only_controls(website):
    client = website.test_client()
    html = client.get("/awards/dancers-choice/2026", follow_redirects=True).get_data(as_text=True)
    assert 'id="lfv-page-options"' in html
    assert 'id="lfv-page-controls"' in html
    css = client.get("/static/css/vault-share.css").get_data(as_text=True)
    js = client.get("/static/js/vault-share.js").get_data(as_text=True)
    assert "grid-template-areas" in css
    assert ".lfv-page-option" in css
    assert "MAX_ITEMS = 6" in js
    assert "Advertised battle (result unconfirmed)" in js
    assert "document.querySelector(\"main\")" in js
