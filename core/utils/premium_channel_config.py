"""Parse the premium channel IDs stored by /bsetting."""

import re


def parse_premium_channel_ids(value) -> list[int]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return []
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, (list, tuple)):
        raise ValueError('Enter comma-separated channel IDs, for example -1001234567890, -1009876543210.')

    channel_ids = []
    for item in value:
        text = str(item).strip()
        if not re.fullmatch(r'-100[0-9]{1,15}', text):
            raise ValueError('Each premium channel ID must be a negative number beginning with -100.')
        channel_id = int(text)
        if channel_id not in channel_ids:
            channel_ids.append(channel_id)
    return channel_ids
