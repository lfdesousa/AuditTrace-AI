"""IR-1 IMAGE-INGEST -- the storage contract, written ONCE against the ABCs.

Every test takes ``family`` (an ``ImageStoreFactory``) and runs against every entry of
``tests/_image_store_families.FAMILIES``. Nothing here names a backend: a future connector
(Dropbox, SharePoint, SMB) is conformant when this file passes with its entry added.
The S3-only layout rules (ADR-062 buckets and prefixes) are in ``TestS3Layout``.
"""

from __future__ import annotations

import inspect
import io
from typing import Any

import pytest

from tests._image_ingest_rig import OTHER, USER, png
from tests._image_store_families import FAMILIES, PRIVATE_BUCKET, SHARED_BUCKET, DictProvider

DATA = png(8, 8)


@pytest.fixture(params=sorted(FAMILIES))
def family(request: pytest.FixtureRequest) -> Any:
    return FAMILIES[request.param]()


def _ref(family: Any, **over: Any) -> Any:
    args = {"image_id": "i1", "tier": "private", "owner": USER, "rendition": "clean", "extension": "png"}
    return family.create_locator().locate(**{**args, **over})


def _write(family: Any, ref: Any, data: bytes = DATA) -> None:
    with io.BytesIO(data) as stream:
        family.create_store().write(ref, stream, length=len(data), content_type="image/png")


class TestShape:
    def test_control_the_object_storage_abc_this_sits_on_is_complete(self) -> None:
        assert DictProvider().health_check() is True

    def test_the_abstract_layer_is_four_abcs(self) -> None:
        from audittrace.services.image_store.abstract.change_feed import ChangeFeed
        from audittrace.services.image_store.abstract.image_store import ImageStore
        from audittrace.services.image_store.abstract.image_store_factory import ImageStoreFactory
        from audittrace.services.image_store.abstract.source_locator import SourceLocator

        for abc, methods in (
            (ImageStore, {"open_read", "write", "stat", "delete"}),
            (ChangeFeed, {"changes"}),
            (SourceLocator, {"scheme", "locate", "parse", "format"}),
            (ImageStoreFactory, {"scheme", "create_store", "create_change_feed", "create_locator"}),
        ):
            assert inspect.isabstract(abc)
            assert abc.__abstractmethods__ == frozenset(methods)

    def test_the_family_is_a_factory_and_its_products_are_the_abstract_products(self, family: Any) -> None:
        from audittrace.services.image_store.abstract.change_feed import ChangeFeed
        from audittrace.services.image_store.abstract.image_store import ImageStore
        from audittrace.services.image_store.abstract.image_store_factory import ImageStoreFactory
        from audittrace.services.image_store.abstract.source_locator import SourceLocator

        assert isinstance(family, ImageStoreFactory)
        assert isinstance(family.create_store(), ImageStore)
        assert isinstance(family.create_change_feed(), ChangeFeed)
        assert isinstance(family.create_locator(), SourceLocator)

    def test_one_family_one_scheme(self, family: Any) -> None:
        assert family.create_locator().scheme == family.scheme
        assert _ref(family).uri.startswith(family.scheme + "://")


class TestStore:
    def test_what_is_written_is_what_is_read(self, family: Any) -> None:
        ref = _ref(family)
        _write(family, ref)
        with family.create_store().open_read(ref) as reader:
            assert reader.read() == DATA

    def test_open_read_is_a_context_manager_and_reads_in_pieces(self, family: Any) -> None:
        ref = _ref(family)
        _write(family, ref)
        handle = family.create_store().open_read(ref)
        assert hasattr(handle, "__enter__") and hasattr(handle, "__exit__")
        with handle as reader:
            first = reader.read(5)
            rest = reader.read()
        assert first == DATA[:5] and first + rest == DATA

    def test_stat_names_the_size_and_the_type(self, family: Any) -> None:
        ref = _ref(family)
        _write(family, ref)
        stat = family.create_store().stat(ref)
        assert (stat.size, stat.content_type) == (len(DATA), "image/png")

    def test_a_missing_object_is_the_named_error_on_read_and_stat(self, family: Any) -> None:
        from audittrace.services.image_store.abstract.image_not_found_error import ImageNotFoundError

        store = family.create_store()
        with pytest.raises(ImageNotFoundError):
            store.stat(_ref(family, image_id="absent"))
        with pytest.raises(ImageNotFoundError), store.open_read(_ref(family, image_id="absent")):
            pass

    def test_delete_removes_and_is_idempotent(self, family: Any) -> None:
        from audittrace.services.image_store.abstract.image_not_found_error import ImageNotFoundError

        ref = _ref(family)
        _write(family, ref)
        store = family.create_store()
        store.delete(ref)
        store.delete(ref)
        with pytest.raises(ImageNotFoundError):
            store.stat(ref)

    def test_a_write_shorter_than_its_declared_length_is_refused(self, family: Any) -> None:
        with io.BytesIO(DATA) as stream, pytest.raises(ValueError):
            family.create_store().write(_ref(family), stream, length=len(DATA) + 1, content_type="image/png")

    def test_two_owners_and_two_tiers_never_share_an_object(self, family: Any) -> None:
        refs = [
            _ref(family, owner=USER),
            _ref(family, owner=OTHER),
            _ref(family, tier="corpus"),
            _ref(family, rendition="thumbnail"),
        ]
        assert len({r.uri for r in refs}) == len(refs)
        _write(family, refs[0])
        from audittrace.services.image_store.abstract.image_not_found_error import ImageNotFoundError

        for other in refs[1:]:
            with pytest.raises(ImageNotFoundError):
                family.create_store().stat(other)


class TestLocator:
    def test_format_and_parse_are_inverse(self, family: Any) -> None:
        locator = family.create_locator()
        ref = _ref(family)
        assert locator.parse(locator.format(ref)) == ref

    @pytest.mark.parametrize("over", [{"tier": "public"}, {"rendition": "raw"}, {"image_id": "../x"}, {"owner": ""}, {"extension": "exe"}])
    def test_a_value_outside_the_closed_sets_is_refused(self, family: Any, over: dict[str, str]) -> None:
        with pytest.raises(ValueError):
            _ref(family, **over)

    def test_a_uri_of_another_scheme_is_refused_by_name(self, family: Any) -> None:
        from audittrace.services.image_store.abstract.source_not_supported_error import SourceNotSupportedError

        with pytest.raises(SourceNotSupportedError) as caught:
            family.create_locator().parse("dropbox://team/folder/a.png")
        assert "not supported" in str(caught.value) and "dropbox" in str(caught.value)


class TestChangeFeed:
    def test_an_upload_only_family_reports_no_change_and_keeps_its_cursor(self, family: Any) -> None:
        batch = family.create_change_feed().changes(cursor=None)
        assert list(batch.changes) == []
        assert family.create_change_feed().changes(cursor=batch.cursor).cursor == batch.cursor


class TestS3Layout:
    """ADR-062: a private image under ``memory-private/{sub}/``, a corpus image in the shared bucket."""

    def _family(self) -> tuple[Any, DictProvider]:
        from audittrace.services.image_store.s3.s3_image_store_factory import S3ImageStoreFactory

        provider = DictProvider()
        return S3ImageStoreFactory(provider=provider, private_bucket=PRIVATE_BUCKET, shared_bucket=SHARED_BUCKET), provider

    def test_a_private_image_uses_the_adr062_key_function(self) -> None:
        from audittrace.services import memory_keys

        family, _ = self._family()
        ref = _ref(family)
        assert ref.uri == f"s3://{PRIVATE_BUCKET}/{memory_keys.physical_key(USER, 'images/i1/clean.png')}"

    def test_a_corpus_image_has_no_subject_in_its_key(self) -> None:
        family, _ = self._family()
        ref = _ref(family, tier="corpus", rendition="thumbnail", extension="jpg")
        assert ref.uri == f"s3://{SHARED_BUCKET}/images/i1/thumbnail.jpg"

    def test_every_reader_is_closed_when_its_block_ends(self) -> None:
        family, provider = self._family()
        ref = _ref(family)
        _write(family, ref)
        with family.create_store().open_read(ref) as reader:
            assert provider.open_readers == 1
            reader.read(3)
        assert provider.open_readers == 0

    def test_the_store_refuses_a_quarantine_key(self) -> None:
        family, _ = self._family()
        with pytest.raises(ValueError):
            family.create_locator().parse(f"s3://{SHARED_BUCKET}/quarantine/u/s/a.png")

    def test_the_factory_resolves_its_own_provider_from_settings(self) -> None:
        from audittrace.services.image_store.s3.s3_image_store_factory import S3ImageStoreFactory

        assert "from_settings" in vars(S3ImageStoreFactory)
