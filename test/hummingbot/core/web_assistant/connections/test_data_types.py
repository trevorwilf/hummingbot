import json
import secrets
import unittest
from dataclasses import dataclass, replace
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase

import aiohttp
from aioresponses import aioresponses

from hummingbot.core.web_assistant.connections.data_types import (
    EndpointRESTRequest,
    RESTMethod,
    RESTRequest,
    RESTResponse,
    WSBinaryRequest,
    WSJSONRequest,
    WSPlainTextRequest,
)


class DataTypesTest(IsolatedAsyncioWrapperTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()

    def test_rest_method_to_str(self):
        method = RESTMethod.GET
        method_str = str(method)

        self.assertEqual("GET", method_str)

    def test_rest_request_shows_only_the_method_and_address_before_the_query(self):
        key = f"FAKE-KEY-{secrets.token_hex(8)}"
        url = "http://127.0.0.1/prices"
        request = RESTRequest(
            method=RESTMethod.POST, url=f"{url}?key={key}", endpoint_url=f"/other?key={key}",
            headers={"X-Key": key}, params={"key": key}, data={"key": key},
            is_auth_required=True, throttler_limit_id=key)
        expected = f"RESTRequest(method=POST, url='{url}')"
        self.assertEqual(expected, repr(request))
        self.assertEqual(expected, str(request))
        self.assertEqual(request, replace(request))
        self.assertNotEqual(request, replace(request, headers={}))
        self.assertEqual(f"{url}?key={key}", request.url)
        self.assertEqual({"X-Key": key}, request.headers)
        self.assertEqual({"key": key}, request.params)
        self.assertEqual({"key": key}, request.data)
        self.assertEqual("RESTRequest(method=GET, url=None)", repr(RESTRequest(RESTMethod.GET)))

    def test_endpoint_request_inherits_the_safe_text(self):
        key = f"FAKE-KEY-{secrets.token_hex(8)}"
        request = EndpointRESTRequestDummy(
            method=RESTMethod.GET, endpoint=f"prices?key={key}", headers={"X-Key": key}, params={"key": key})
        expected = f"EndpointRESTRequestDummy(method=GET, url='{request.base_url}/prices')"
        self.assertEqual(expected, repr(request))
        self.assertEqual(expected, str(request))

    def test_dataclass_endpoint_request_keeps_the_safe_text(self):
        @dataclass
        class DecoratedRequest(EndpointRESTRequest):
            base_url = "http://127.0.0.1"

        key = f"FAKE-KEY-{secrets.token_hex(8)}"
        for method, fields in ((RESTMethod.GET, {"params": {"key": key}}), (RESTMethod.POST, {"data": {"key": key}})):
            with self.subTest(method=method):
                request = DecoratedRequest(
                    method=method, endpoint=f"prices?key={key}", headers={"X-Key": key}, **fields)
                expected = f"DecoratedRequest(method={method}, url='http://127.0.0.1/prices')"
                self.assertEqual(expected, repr(request))
                self.assertEqual(expected, str(request))
                self.assertEqual(f"http://127.0.0.1/prices?key={key}", request.url)
                self.assertEqual({"X-Key": key}, request.headers)
                self.assertEqual({"key": key}, request.params if method == RESTMethod.GET else json.loads(request.data))

    def test_websocket_requests_show_only_the_class(self):
        key = f"FAKE-KEY-{secrets.token_hex(8)}"
        for cls, payload in ((WSJSONRequest, {"key": key}), (WSPlainTextRequest, key), (WSBinaryRequest, key.encode())):
            with self.subTest(cls=cls):
                request = cls(payload=payload, throttler_limit_id=key, is_auth_required=True)
                self.assertEqual(f"{cls.__name__}()", repr(request))
                self.assertEqual(f"{cls.__name__}()", str(request))
                self.assertEqual(payload, request.payload)
                self.assertEqual(request, replace(request))
                self.assertNotEqual(request, replace(request, throttler_limit_id=None))

    @aioresponses()
    async def test_rest_response_properties(self, mocked_api):
        url = "https://some.url"
        body = {"one": 1}
        body_str = json.dumps(body)
        headers = {"content-type": "application/json"}
        mocked_api.get(url=url, body=body_str, headers=headers)
        aiohttp_client_session = aiohttp.ClientSession()
        aiohttp_response = await (aiohttp_client_session.get(url))

        response = RESTResponse(aiohttp_response)

        self.assertEqual(url, response.url)
        self.assertEqual(RESTMethod.GET, response.method)
        self.assertEqual(200, response.status)
        self.assertEqual(headers, response.headers)

        json_ = await (response.json())

        self.assertEqual(body, json_)

        text = await (response.text())

        self.assertEqual(body_str, text)
        await (aiohttp_client_session.close())

    @aioresponses()
    async def test_rest_response_with_test_properties(self, mocked_api):
        url = "https://some.url"
        data = '{"one": 1}'
        data_str = data.encode("utf-8")
        body = f'{data_str}'
        body_str = json.dumps(body)
        headers = {"content-type": "text/html"}
        mocked_api.get(url=url, body=body_str, headers=headers)
        aiohttp_client_session = aiohttp.ClientSession()
        aiohttp_response = await (aiohttp_client_session.get(url))

        response = RESTResponse(aiohttp_response)

        self.assertEqual(url, response.url)
        self.assertEqual(RESTMethod.GET, response.method)
        self.assertEqual(200, response.status)
        self.assertEqual(headers, response.headers)

        json_ = await (response.json())

        self.assertEqual(body, json_)

    @aioresponses()
    async def test_rest_response_repr(self, mocked_api):
        key = f"FAKE-KEY-{secrets.token_hex(8)}"
        address = "http://127.0.0.1/prices"
        url = f"{address}?key={key}"
        body = {"key": key}
        body_str = json.dumps(body)
        headers = {"content-type": "application/json", "X-Key": key}
        mocked_api.get(url=url, body=body_str, headers=headers, status=202)
        async with aiohttp.ClientSession() as session:
            response = RESTResponse(await session.get(url))
            expected = f"RESTResponse(url='{address}', method=GET, status=202)"
            self.assertEqual(expected, repr(response))
            self.assertEqual(expected, str(response))
            self.assertEqual(url, response.url)
            self.assertEqual(key, response.headers["X-Key"])
            self.assertEqual(body, await response.json())

    @aioresponses()
    async def test_rest_response_plain_text_returns_as_string(self, mocked_api):
        """Test that plain text responses that can't be parsed as JSON return as strings"""
        url = "https://some.url"
        body = "pong"  # Plain text response
        headers = {"content-type": "text/plain"}
        mocked_api.get(url=url, body=body, headers=headers)
        aiohttp_client_session = aiohttp.ClientSession()
        aiohttp_response = await (aiohttp_client_session.get(url))

        response = RESTResponse(aiohttp_response)

        # json() should return the plain text string when JSONDecodeError occurs
        result = await response.json()

        self.assertEqual(body, result)
        await (aiohttp_client_session.close())

    @aioresponses()
    async def test_rest_response_plain_text_with_valid_json_returns_parsed(self, mocked_api):
        """Test that plain text responses containing valid JSON are parsed"""
        url = "https://some.url"
        body_dict = {"status": "ok"}
        body = json.dumps(body_dict)  # Valid JSON in plain text
        headers = {"content-type": "text/plain"}
        mocked_api.get(url=url, body=body, headers=headers)
        aiohttp_client_session = aiohttp.ClientSession()
        aiohttp_response = await (aiohttp_client_session.get(url))

        response = RESTResponse(aiohttp_response)

        # json() should parse the JSON and return the dict
        result = await response.json()

        self.assertEqual(body_dict, result)
        await (aiohttp_client_session.close())


class EndpointRESTRequestDummy(EndpointRESTRequest):
    @property
    def base_url(self) -> str:
        return "https://some.url"


class EndpointRESTRequestTest(unittest.TestCase):
    def test_constructs_url_from_endpoint(self):
        endpoint = "some/endpoint"
        alt_endpoint = "/some/endpoint"
        request = EndpointRESTRequestDummy(method=RESTMethod.GET, endpoint=endpoint)
        alt_request = EndpointRESTRequestDummy(method=RESTMethod.GET, endpoint=alt_endpoint)

        url = request.url
        alt_url = alt_request.url

        self.assertEqual(f"{request.base_url}/{endpoint}", url)
        self.assertEqual(url, alt_url)

    def test_raises_on_no_url_and_no_endpoint(self):
        with self.assertRaises(ValueError):
            EndpointRESTRequestDummy(method=RESTMethod.GET)

    def test_raises_on_params_supplied_to_post_request(self):
        endpoint = "some/endpoint"
        params = {"one": 1}

        with self.assertRaises(ValueError):
            EndpointRESTRequestDummy(
                method=RESTMethod.POST,
                endpoint=endpoint,
                params=params,
            )

    def test_data_to_str(self):
        endpoint = "some/endpoint"
        data = {"one": 1}

        request = EndpointRESTRequestDummy(
            method=RESTMethod.POST,
            endpoint=endpoint,
            data=data,
        )

        self.assertIsInstance(request.data, str)
        self.assertEqual(data, json.loads(request.data))

    def test_raises_on_data_supplied_to_non_post_request(self):
        endpoint = "some/endpoint"
        data = {"one": 1}

        with self.assertRaises(ValueError):
            EndpointRESTRequestDummy(
                method=RESTMethod.GET,
                endpoint=endpoint,
                data=data,
            )

    def test_raises_on_params_supplied_to_put_request(self):
        endpoint = "some/endpoint"
        params = {"one": 1}

        with self.assertRaises(ValueError):
            EndpointRESTRequestDummy(
                method=RESTMethod.PUT,
                endpoint=endpoint,
                params=params,
            )

    def test_raises_on_params_supplied_to_patch_request(self):
        endpoint = "some/endpoint"
        params = {"one": 1}

        with self.assertRaises(ValueError):
            EndpointRESTRequestDummy(
                method=RESTMethod.PATCH,
                endpoint=endpoint,
                params=params,
            )

    def test_data_to_str_for_put_request(self):
        endpoint = "some/endpoint"
        data = {"one": 1}

        request = EndpointRESTRequestDummy(
            method=RESTMethod.PUT,
            endpoint=endpoint,
            data=data,
        )

        self.assertIsInstance(request.data, str)
        self.assertEqual(data, json.loads(request.data))

    def test_data_to_str_for_patch_request(self):
        endpoint = "some/endpoint"
        data = {"one": 1}

        request = EndpointRESTRequestDummy(
            method=RESTMethod.PATCH,
            endpoint=endpoint,
            data=data,
        )

        self.assertIsInstance(request.data, str)
        self.assertEqual(data, json.loads(request.data))

    def test_patch_method_to_str(self):
        method = RESTMethod.PATCH
        method_str = str(method)

        self.assertEqual("PATCH", method_str)
