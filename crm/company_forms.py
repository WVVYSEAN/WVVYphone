from django import forms

from .models import Company, CompanyActivity


class CompanyProfileForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ['website', 'email', 'phone', 'linkedin', 'industry', 'hq_location', 'size', 'sec_cik', 'notes'] + [name for metric in ('valuation', 'aum', 'annual_revenue') for name in (metric, metric + '_currency', metric + '_as_of', metric + '_source', metric + '_estimated')]
        labels = {'hq_location': 'Headquarters', 'size': 'Company size', 'sec_cik': 'SEC CIK'}
        widgets = {'notes': forms.Textarea(attrs={'rows': 5})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for metric in ('valuation', 'aum', 'annual_revenue'):
            self.fields[metric + '_currency'].required = False

    def clean(self):
        cleaned = super().clean()
        for metric in ('valuation', 'aum', 'annual_revenue'):
            cleaned[metric + '_currency'] = cleaned.get(metric + '_currency') or 'USD'
            if cleaned.get(metric) is not None:
                for suffix in ('_as_of', '_source'):
                    if not cleaned.get(metric + suffix):
                        self.add_error(metric + suffix, 'Add a date and source for this financial figure.')
        return cleaned

    def clean_sec_cik(self):
        value = self.cleaned_data['sec_cik'].strip()
        if value and (not value.isascii() or not value.isdigit() or int(value) == 0):
            raise forms.ValidationError('Enter a valid SEC CIK using up to 10 digits.')
        return value.zfill(10) if value else ''


class CompanyActivityForm(forms.ModelForm):
    class Meta:
        model = CompanyActivity
        fields = ['title', 'summary']
        labels = {'title': 'What happened?', 'summary': 'Details'}
        widgets = {'summary': forms.Textarea(attrs={'rows': 3}),
                   'title': forms.TextInput(attrs={'placeholder': 'Meeting, company update, or research note'})}
