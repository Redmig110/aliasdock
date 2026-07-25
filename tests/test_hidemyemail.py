import unittest
from unittest.mock import AsyncMock

from hidemyemail_generator.hidemyemail import HideMyEmail


class HideMyEmailLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = HideMyEmail(cookies="test-cookie")
        self.client._request_json = AsyncMock(return_value={"success": True})

    async def test_deactivates_by_anonymous_id(self):
        await self.client.deactivate_email("anonymous-id")

        self.client._request_json.assert_awaited_once_with(
            "POST",
            f"{self.client.base_url_v1}/deactivate",
            params=self.client.params,
            json={"anonymousId": "anonymous-id"},
        )

    async def test_reactivates_by_anonymous_id(self):
        await self.client.reactivate_email("anonymous-id")

        self.client._request_json.assert_awaited_once_with(
            "POST",
            f"{self.client.base_url_v1}/reactivate",
            params=self.client.params,
            json={"anonymousId": "anonymous-id"},
        )

    async def test_deletes_by_anonymous_id(self):
        await self.client.delete_email("anonymous-id")

        self.client._request_json.assert_awaited_once_with(
            "POST",
            f"{self.client.base_url_v1}/delete",
            params=self.client.params,
            json={"anonymousId": "anonymous-id"},
        )

    async def test_updates_metadata_by_anonymous_id(self):
        await self.client.update_email_metadata("anonymous-id", "Project label")

        self.client._request_json.assert_awaited_once_with(
            "POST",
            f"{self.client.base_url_v1}/updateMetaData",
            params=self.client.params,
            json={"anonymousId": "anonymous-id", "label": "Project label"},
        )

    async def test_updates_metadata_note_when_supplied(self):
        await self.client.update_email_metadata(
            "anonymous-id", "Project label", note="Project note"
        )

        self.client._request_json.assert_awaited_once_with(
            "POST",
            f"{self.client.base_url_v1}/updateMetaData",
            params=self.client.params,
            json={
                "anonymousId": "anonymous-id",
                "label": "Project label",
                "note": "Project note",
            },
        )


if __name__ == "__main__":
    unittest.main()
