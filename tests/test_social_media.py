from app.adapters.social_media import avatar_url
from app.adapters.apify import ApifyAdapter
from app.adapters.base import RawProviderResponse


def test_profile_photos_survive_normalization():
    for item in [{'username':'creator','profilePicUrlHD':'https://cdninstagram.com/photo.jpg'},
                 {'authorMeta':{'name':'creator','avatar':'https://tiktokcdn.com/photo.jpg'}}]:
        out=ApifyAdapter(price_micro=1000).normalize('social.profile',RawProviderResponse(status_code=200,payload={'items':[item]},duration_ms=1))
        assert out['profile']['avatar_url'].endswith('/photo.jpg')


def test_post_photos_survive_normalization():
    item={'webVideoUrl':'https://www.tiktok.com/@creator/video/1234567890123456789','authorMeta':{'name':'creator','avatar':'https://tiktokcdn.com/photo.jpg'}}
    out=ApifyAdapter(price_micro=1000).normalize('social.posts',RawProviderResponse(status_code=200,payload={'items':[item]},duration_ms=1))
    assert out['posts'][0]['author_avatar_url']=='https://tiktokcdn.com/photo.jpg'


def test_nested_photo_and_unsafe_scheme():
    assert avatar_url({'avatar_larger':{'url_list':['https://tiktokcdn.com/photo.jpg']}})=='https://tiktokcdn.com/photo.jpg'
    assert avatar_url({'avatar':'javascript:alert(1)'}) is None
    assert avatar_url({'avatar':'https://user:password@example.com/p.jpg'}) is None
