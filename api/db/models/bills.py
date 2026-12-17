from functools import lru_cache
from sqlalchemy import Column, String, ForeignKey, DateTime, Integer, Boolean, Text
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY, TSVECTOR
from sqlalchemy import inspect
from sqlalchemy.orm import deferred, relationship
from .. import Base
from .common import PrimaryUUID, LinkBase, RelatedEntityBase
from .jurisdiction import LegislativeSession
from .people_orgs import Organization, Person


@lru_cache(100)
def _jid_to_abbr(jid):
    return jid.split(":")[-1].split("/")[0]


class Bill(Base):
    __tablename__ = "opencivicdata_bill"

    id = Column(String, primary_key=True, index=True)
    identifier = Column(String)
    title = Column(String)
    # important for ARRAY types to use Text to avoid casting to String
    classification = Column(ARRAY(Text))
    subject = Column(ARRAY(Text))
    extras = Column(JSONB)
    created_at = Column(DateTime(timezone=True))
    updated_at = Column(DateTime(timezone=True))

    from_organization_id = Column(String, ForeignKey(Organization.id))
    from_organization = relationship("Organization")
    legislative_session_id = Column(
        UUID(as_uuid=True), ForeignKey(LegislativeSession.id)
    )
    legislative_session = relationship("LegislativeSession")

    abstracts = relationship("BillAbstract", back_populates="bill")
    other_titles = relationship("BillTitle", back_populates="bill")
    other_identifiers = relationship("BillIdentifier", back_populates="bill")
    sponsorships = relationship("BillSponsorship", back_populates="bill")
    actions = relationship("BillAction", back_populates="bill")
    sources = relationship("BillSource", back_populates="bill")
    documents = relationship("BillDocument", back_populates="bill")
    versions = relationship("BillVersion", back_populates="bill")
    votes = relationship("VoteEvent", back_populates="bill")
    related_bills = relationship(
        "RelatedBill", back_populates="bill", foreign_keys="RelatedBill.bill_id"
    )

    @property
    def jurisdiction(self):
        return self.legislative_session.jurisdiction

    @property
    def session(self):
        return self.legislative_session.identifier

    @property
    def openstates_url(self):
        abbr = _jid_to_abbr(self.legislative_session.jurisdiction_id)
        identifier = self.identifier.replace(" ", "")
        return f"https://openstates.org/{abbr}/bills/{self.session}/{identifier}/"

    # computed fields
    first_action_date = Column(String)
    latest_action_date = Column(String)
    latest_action_description = Column(String)
    latest_passage_date = Column(String)

    # BROKER-539: the stored stage, computed by openstates-core (one rule, the broker's eight stage names) and
    # filled by its guarded command. NULL until the fill reaches the bill. api-v3 only reads them.
    # stage: Introduced / In committee / Passed one chamber / ... (the broker's eight names)
    stage = Column(String)
    # stage_number: 1-6; NULL for Failed and Vetoed
    stage_number = Column(Integer)
    # stage_group: introduced / committee / passed_one / passed_both / law / failed
    stage_group = Column(String)
    # stopped_in: Failed or Vetoed only: lower / upper / legislature / executive
    stopped_in = Column(String)


class BillRelatedBase(PrimaryUUID):
    @declared_attr
    def bill_id(cls):
        return Column("bill_id", ForeignKey(Bill.id))

    @declared_attr
    def bill(cls):
        return relationship(Bill)


class BillAbstract(BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billabstract"

    abstract = Column(String)
    note = Column(String)


class BillTitle(BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billtitle"

    title = Column(String)
    note = Column(String)


class BillIdentifier(BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billidentifier"

    identifier = Column(String)
    bill_id = Column(String, ForeignKey(Bill.id))


class BillAction(BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billaction"

    organization_id = Column(String, ForeignKey(Organization.id))
    organization = relationship(Organization)
    description = Column(String)
    date = Column(String)
    classification = Column(ARRAY(Text), default=list)
    order = Column(Integer)
    related_entities = relationship("BillActionRelatedEntity", back_populates="action")


class BillActionRelatedEntity(RelatedEntityBase, Base):
    __tablename__ = "opencivicdata_billactionrelatedentity"

    action_id = Column(UUID(as_uuid=True), ForeignKey(BillAction.id))
    action = relationship(BillAction, back_populates="related_entities")
    name = Column(String)
    entity_type = Column(String)
    organization_id = Column(String, ForeignKey(Organization.id))
    person_id = Column(String, ForeignKey(Person.id))


class RelatedBill(PrimaryUUID, Base):
    __tablename__ = "opencivicdata_relatedbill"

    bill_id = Column(String, ForeignKey(Bill.id))
    bill = relationship(Bill, foreign_keys=[bill_id])
    related_bill_id = Column(String, ForeignKey(Bill.id))
    related_bill = relationship(Bill, foreign_keys=[related_bill_id])

    identifier = Column(String)
    legislative_session = Column(String)  # not a FK, it can be unknown
    relation_type = Column(String)
    # OPEN-641: the legislature's own word for the link (OPEN-640's column, core migration data.0052). Deferred, so
    # no ordinary query selects it: a database without the column yet answers as before. BillPagination loads it
    # only when relation_label_column_present() says the column is there.
    ddp_relation_label = deferred(Column(String))

    @property
    def label(self):
        """The legislature's word, or None: never read lazily (that would query a column that may not exist), and
        an empty string is no word."""
        if "ddp_relation_label" in inspect(self).unloaded:
            return None
        return self.ddp_relation_label or None


class BillSponsorship(RelatedEntityBase, BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billsponsorship"

    primary = Column(Boolean)
    classification = Column(String)


class BillSource(LinkBase, BillRelatedBase, Base):
    __tablename__ = "opencivicdata_billsource"


class DocVerBase(BillRelatedBase):
    """base class for document & version"""

    note = Column(String)
    date = Column(String)
    extras = Column(JSONB)


class DocumentLinkBase(PrimaryUUID):
    media_type = Column(String)
    url = Column(String)


class BillDocument(DocVerBase, Base):
    __tablename__ = "opencivicdata_billdocument"

    classification = Column(String)
    links = relationship("BillDocumentLink", back_populates="document")


class BillVersion(DocVerBase, Base):
    __tablename__ = "opencivicdata_billversion"

    classification = Column(String)
    links = relationship("BillVersionLink", back_populates="version")


class BillDocumentLink(DocumentLinkBase, Base):
    __tablename__ = "opencivicdata_billdocumentlink"

    document_id = Column(UUID(as_uuid=True), ForeignKey(BillDocument.id))
    document = relationship(BillDocument)


class BillVersionLink(DocumentLinkBase, Base):
    __tablename__ = "opencivicdata_billversionlink"

    version_id = Column(UUID(as_uuid=True), ForeignKey(BillVersion.id))
    version = relationship(BillVersion)


class SearchableBill(Base):
    __tablename__ = "opencivicdata_searchablebill"

    id = Column(Integer, primary_key=True, index=True)
    search_vector = Column(TSVECTOR)
    bill_id = Column(String, ForeignKey(Bill.id))
    bill = relationship(Bill)


class BillVersionDocument(Base):
    """
    Permanent per-version archive of a bill's original document + extracted text
    (PLAN-bill-document-provenance.md, Phase 1), written by openstates-core's
    archive_bill_versions(). Not FK-linked to BillVersion/BillVersionLink -- those rows get
    deleted and recreated with new ids on any version-list change, so archived rows are matched
    by content (bill_id, version_note, version_date, source_url) instead. See OPEN-13.
    """

    __tablename__ = "ddp_bill_version_document"

    id = Column(Integer, primary_key=True, index=True)
    bill_id = Column(String, ForeignKey(Bill.id))
    bill = relationship(Bill)
    version_note = Column(String)
    version_date = Column(String)
    source_url = Column(String)
    media_type = Column(String)
    raw_text = Column(Text)
    is_error = Column(Boolean)
    diff_from_previous_version = Column(Text)
    # OPEN-422/OPEN-492: written by openstates-core's archiver: True = a real bill version,
    # False = a procedural paper (a committee amendment list, a comparison sheet), NULL = not
    # decided yet. Deferred so a plain query of this table never selects it: the column is added
    # by a core migration, and the Mac's replica (logical replication carries rows, not schema
    # changes) may not have it for a while. Read it only through api/bill_version_flag.py.
    is_bill_version = deferred(Column(Boolean))
    # OPEN-539/OPEN-540: the archived document (ddp_bill_version_document.id) that
    # diff_from_previous_version was actually computed against, written by the archiver and by
    # recompute-diff-order. NULL where there is no stored comparison, and on rows not stamped yet.
    # Deferred and read only through api/bill_version_flag.py, for the same reason as above.
    diff_baseline_id = deferred(Column(Integer))
    # SYNC-65: mapped so /bills?document_updated_since= can filter on it directly -- this
    # column already exists on the underlying table (Django's own auto_now=True field), just
    # wasn't mapped here since nothing previously needed to query it.
    updated_at = Column(DateTime(timezone=True))
