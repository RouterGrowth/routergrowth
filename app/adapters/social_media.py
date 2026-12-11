"""Public media fields retained by social data adapters."""
from urllib.parse import urlsplit


def image_url(source):
    if isinstance(source, dict):
        source=source.get('url_list') or source.get('url') or source.get('urls')
    if isinstance(source, list):
        source=next((s for s in source if isinstance(s,str) and s.startswith('https://')),None)
    if not isinstance(source,str): return None
    try:
        u=urlsplit(source)
        if u.scheme=='https' and u.hostname and not u.username and not u.password: return source
    except ValueError: pass
    return None


def avatar_url(source):
    for key in ('avatar_url','author_avatar_url','avatarLarger','avatarMedium','avatarThumb','avatar_larger','avatar_medium','avatar_thumb','profilePicUrlHD','profilePicUrl','profile_pic_url_hd','profile_pic_url','profilePicture','profileImageUrl','profile_picture_url','profile_image_url_https','avatar','avatarUrl'):
        url=image_url(source.get(key))
        if url: return url
    return None
