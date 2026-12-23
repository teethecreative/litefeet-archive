import unittest
from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from dca_rebuild.dca_outreach import nomination_only_emails
from dca_rebuild.final_voting import (
    TABLES, Election, Category, Candidate, WriteIn, Ballot, Vote,
    activate_pending_writeins, writein_candidate, eligible_ballot_candidate, next_midnight, rows, tally,
)
from dca_rebuild.models import Base


class AutomaticWriteInTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=TABLES)
        self.db = sessionmaker(bind=engine)()
        self.category = Category(id=1,name="Example",position=1,paused=False,runoff_round=0)
        self.election = Election(id=1,initialized=True,paused=False,released=False)
        self.db.add_all([self.category,self.election])
        self.db.flush()

    def tearDown(self):
        self.db.close()

    def test_midnight_refresh_uses_new_york_time_across_dst(self):
        self.assertEqual(next_midnight(datetime(2026,3,8,5)),datetime(2026,3,9,4))
        self.assertEqual(next_midnight(datetime(2026,11,1,4)),datetime(2026,11,2,5))

    def test_new_writeins_are_active_and_normalized_duplicates_reuse_candidate(self):
        original = writein_candidate(self.db,self.category,"  Example  Dancer ")
        self.assertTrue(original.active)
        self.db.flush()
        duplicate = writein_candidate(self.db,self.category,"example dancer")
        self.assertEqual(original.id,duplicate.id)
        self.assertEqual(self.db.query(WriteIn).count(),1)

    def test_legacy_writeins_count_automatically_without_reinstating_rejections(self):
        moment=datetime(2026,12,10)
        pending=Candidate(id=-1,category_id=1,name="Pending",active=False,position=100001,nomination_count=0)
        removed=Candidate(id=-2,category_id=1,name="Removed",active=False,position=100002,nomination_count=0,disqualified_at=moment)
        finalist=Candidate(id=5,category_id=1,name="Finalist",active=True,position=1,nomination_count=5)
        reserve=Candidate(id=6,category_id=1,name="Reserve",active=False,position=2,nomination_count=1)
        ballot=Ballot(id=1,voter="voter",submitted_at=moment)
        self.db.add_all([pending,removed,finalist,reserve,ballot,
                         WriteIn(candidate_id=-1,category_id=1,normalized_name="pending"),
                         WriteIn(candidate_id=-2,category_id=1,normalized_name="removed"),
                         Vote(ballot_id=1,category_id=1,candidate_id=-1,round=0)])
        self.db.flush()
        self.assertEqual(activate_pending_writeins(self.db),1)
        self.assertEqual(activate_pending_writeins(self.db),0)
        self.assertTrue(pending.active)
        self.assertFalse(removed.active)
        self.assertFalse(reserve.active)
        self.assertEqual(tally(self.db)[pending.id],1)
        public=rows(self.db,self.election,datetime(2026,12,23))[0]["people"]
        self.assertEqual([p["name"] for p in public],["Pending","Finalist"])
        self.assertEqual([p["writein"] for p in public],[True,False])
        self.assertTrue(all(p["total"] is None for p in public))
        self.assertEqual(eligible_ballot_candidate(self.db,self.category,pending.id).id,pending.id)
        self.assertIsNone(eligible_ballot_candidate(self.db,self.category,removed.id))
        self.category.runoff_round=1
        self.assertIsNone(eligible_ballot_candidate(self.db,self.category,pending.id))
        self.category.runoff_round=0
        self.assertEqual([p["name"] for p in rows(self.db,self.election,datetime(2026,12,23),admin=True)[0]["people"]],["Pending","Finalist"])
        self.election.released=True
        self.assertEqual([p["name"] for p in rows(self.db,self.election,datetime(2027,1,2))[0]["people"]],["Pending","Finalist"])


class NominationOnlyAudienceTests(unittest.TestCase):
    def test_actual_2026_nominators_only_and_exclude_any_ballot_by_mailbox(self):
        engine=create_engine("sqlite://")
        with engine.begin() as db:
            for ddl in [
                "CREATE TABLE ledger_dca_editions (id INTEGER, year INTEGER)",
                "CREATE TABLE ledger_dca_nomination_entries (edition_id INTEGER, submitter_hash TEXT, submitter_email TEXT)",
                "CREATE TABLE ledger_dca_nomination_submissions (edition_id INTEGER, submitter_hash TEXT)",
                "CREATE TABLE ledger_dca_nomination_contacts (submitter_hash TEXT, email_address TEXT)",
                "CREATE TABLE dca_final_ballot_2026 (voter TEXT)",
            ]:
                db.execute(text(ddl))
            db.execute(text("INSERT INTO ledger_dca_editions VALUES (1,2026),(2,2023)"))
            db.execute(text("""INSERT INTO ledger_dca_nomination_entries VALUES
                (1,'nom',' NOM@example.com '),(1,'nom','nom@example.com'),
                (1,'voted','voted@example.com'),(1,'anotherhash','same@example.com'),
                (1,'anonymous',NULL),(2,'old','old@example.com')"""))
            db.execute(text("""INSERT INTO ledger_dca_nomination_contacts VALUES
                ('nom','nom@example.com'),('other_voter','SAME@example.com'),
                ('verifiedonly','only@example.com'),('legacy','legacy@example.com')"""))
            db.execute(text("INSERT INTO ledger_dca_nomination_submissions VALUES (1,'legacy'),(1,'nom')"))
            db.execute(text("INSERT INTO dca_final_ballot_2026 VALUES ('voted'),('other_voter')"))
            self.assertEqual(nomination_only_emails(db),{"nom@example.com","legacy@example.com"})
            db.execute(text("INSERT INTO dca_final_ballot_2026 VALUES ('nom')"))
            self.assertEqual(nomination_only_emails(db),{"legacy@example.com"})


if __name__=="__main__":
    unittest.main()
