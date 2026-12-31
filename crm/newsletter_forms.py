import json

from django import forms

from .models import NewsletterBroadcast, NewsletterList


class NewsletterListForm(forms.ModelForm):
    class Meta:
        model = NewsletterList
        fields = ['name', 'postal_address', 'active']


class NewsletterBroadcastForm(forms.ModelForm):
    body = forms.CharField(max_length=100000, widget=forms.Textarea(attrs={'rows': 16}))

    class Meta:
        model = NewsletterBroadcast
        fields = ['subject', 'body']

    def clean_subject(self):
        subject = self.cleaned_data['subject']
        if '\r' in subject or '\n' in subject:
            raise forms.ValidationError('Subject must be a single line.')
        return subject


class SignupForm(forms.Form):
    email = forms.EmailField(max_length=254)
    name = forms.CharField(max_length=200, required=False)
    first_name = forms.CharField(max_length=100, required=False)
    last_name = forms.CharField(max_length=100, required=False)
    phone = forms.CharField(max_length=50, required=False)
    company = forms.CharField(max_length=200, required=False)
    role = forms.CharField(max_length=200, required=False)
    linkedin = forms.URLField(max_length=200, required=False)
    location = forms.CharField(max_length=200, required=False)
    industry = forms.CharField(max_length=200, required=False)
    consent_text = forms.CharField(max_length=1000, required=False)
    metadata = forms.JSONField(required=False)

    def clean_email(self):
        return self.cleaned_data['email'].lower()

    def clean_metadata(self):
        value = self.cleaned_data.get('metadata') or {}
        if not isinstance(value, dict) or len(json.dumps(value)) > 8000:
            raise forms.ValidationError('Metadata must be an object of at most 8,000 characters.')
        return value
