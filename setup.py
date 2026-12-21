# -*- coding: utf-8 -*-

from setuptools import setup

packages = [
    "somfy_protect_api",
    "somfy_protect_api.api",
    "somfy_protect_api.api.devices",
]

package_data = {"somfy_protect_api": ["certs/*.pem", "py.typed", "ASYNC_NOTICE.md"]}

install_requires = [
    "requests>=2.25.1,<3.0.0",
    "requests-oauthlib>=2.0.0,<3.0.0",
    "oauthlib>=3.2.0,<5.0.0",
    "aenum>=3.1.0,<4.0.0",
    "certifi>=2021.10.8",
    "urllib3>=1.26,<3.0",
]

setup_kwargs = {
    "name": "somfy_protect_api",
    "version": "0.4.0",
    "description": "Python3 API Client for Somfy Protect (Home Alarm)",
    "author": "Minims",
    "author_email": "github@minims.fr",
    "maintainer": None,
    "maintainer_email": None,
    "license": "GNU General Public License v3.0",
    "url": "https://github.com/Minims/somfy-protect-api",
    "packages": packages,
    "package_data": package_data,
    "install_requires": install_requires,
    "extras_require": {
        "async": ["aiohttp>=3.12,<4.0", "yarl>=1.13,<2.0"],
        "webrtc": ["aiohttp>=3.12,<4.0", "yarl>=1.13,<2.0", "aiortc>=1.14,<2"],
    },
    "python_requires": ">=3.10,<4.0",
}


setup(**setup_kwargs)
