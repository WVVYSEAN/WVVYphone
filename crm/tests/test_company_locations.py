from django.test import TestCase
from django.utils import timezone
from crm.tests import test_company_directory as directory_tests
from crm.models import Company,CompanyActivity
from crm.services.company_locations import business_location,save_business_location

class LocationEnrichmentTests(TestCase):
 def setUp(self):
  directory_tests.CompanyDirectoryTests.setUp(self)
  self.company=Company.objects.create(workspace=self.ws,company_name='Acme',sec_cik='0000012345',sec_verified_cik='0000012345',sec_verified_at=timezone.now())
  self.data={'cik':'12345','name':'Acme LLC','addresses':{'business':{'street1':'100 Main Street','city':'LOS ANGELES','stateOrCountry':'CA','zipCode':'90001'}}}
 def test_saves_source_and_preserves_existing_location_and_contact_locations(self):
  self.assertTrue(save_business_location(self.company,self.data))
  self.company.refresh_from_db();self.assertIn('California',self.company.hq_location)
  self.assertIn('SEC business address',self.company.hq_location)
  self.assertTrue(CompanyActivity.objects.filter(company=self.company,external_id='location:0000012345').exists())
  self.company.hq_location='Austin, Texas';self.company.save()
  self.assertFalse(save_business_location(self.company,self.data))
  self.company.refresh_from_db();self.assertEqual(self.company.hq_location,'Austin, Texas')
  self.employee.refresh_from_db();self.assertEqual(self.employee.location,'')
 def test_skips_care_of_registered_agent_foreign_and_missing_addresses(self):
  for street in ['C/O Registered Agents Inc','CARE OF Example LLC','Registered Agent Services','P.O. Box 123','']:
   data={**self.data,'addresses':{'business':{**self.data['addresses']['business'],'street1':street}}}
   self.assertIsNone(business_location(data))
  self.data['addresses']['business']['stateOrCountry']='E9'
  self.assertIsNone(business_location(self.data))
 def test_changed_or_unverified_matches_cannot_be_written(self):
  Company.objects.filter(pk=self.company.pk).update(sec_verified_cik='0000099999')
  self.assertFalse(save_business_location(self.company,self.data))
  self.assertFalse(CompanyActivity.objects.filter(company=self.company).exists())

 def test_country_only_data_is_reported_as_missing(self):
  from crm.company_views import directory
  from crm.services.company_search import missing_location_count
  from crm.models import Contact
  Contact.objects.filter(workspace=self.ws).update(location='United States')
  self.assertEqual(missing_location_count(directory(self.ws),self.ws),1)
  self.assertTrue(save_business_location(self.company,self.data))
  self.assertEqual(missing_location_count(directory(self.ws),self.ws),0)
