"""Laptop-side hands package for Sabha Skydive.

Drives a dedicated agent-owned Chrome instance over CDP without touching the user's browser or GPU.
Depends only on the standard library, aiohttp, and cryptography; must never import hub modules.
"""
