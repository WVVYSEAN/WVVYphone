"""Validation for public raster image uploads."""
from io import BytesIO
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image, UnidentifiedImageError


def clean_image(upload):
    if upload.size > 10 * 1024 * 1024:
        raise ValueError('Image exceeds the 10 MB limit.')
    try:
        with Image.open(upload) as image:
            if image.format not in {'PNG', 'JPEG', 'GIF', 'WEBP'}:
                raise ValueError('Use a PNG, JPEG, GIF, or WebP image.')
            if image.width * image.height > 20_000_000:
                raise ValueError('Image exceeds the 20 megapixel limit.')
            image.load()
            output = BytesIO()
            image.convert('RGBA').save(output, format='PNG')
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('Upload a valid image.') from exc
    return SimpleUploadedFile(f'{uuid4().hex}.png', output.getvalue(), content_type='image/png')
