"""
Allowed input values for the Apify leads-scraper actor (T1XDXWc1L92AfIJtd).

GENERATED FILE — do not hand-edit. Taken from the actor's published input schema
(build 9WR3Zax5SViooHWSz, built 2026-08-02T04:29:24.733Z). The actor
validates these fields strictly and rejects the whole run with HTTP 400 for any
value outside the lists below, so this must be regenerated whenever the actor is
rebuilt: GET https://api.apify.com/v2/acts/T1XDXWc1L92AfIJtd for the latest
build id, then GET https://api.apify.com/v2/actor-builds/<build_id>.

Translation of values saved by older versions of the search form lives in
apify_legacy.py.
"""

# ── Enum fields ───────────────────────────────────────────────────────────────

SENIORITY_OPTIONS = [
    ('c_level', 'C-Suite'),
    ('vp_level', 'VP'),
    ('director_level', 'Director'),
    ('manager_level', 'Manager'),
]

COMPANY_SIZE_OPTIONS = [
    '0-9', '10-19', '20-49', '50-99', '100-249', '250-499', '500-999', '1000-4999', '5000-9999',
    '10000+',
]

REVENUE_OPTIONS = [
    '< 500K', '500K-10M', '10M-50M', '50M-100M', '100M-500M', '500M-1B', '1B+',
]

INDUSTRY_OPTIONS = [
    'Accommodation', 'Accounting', 'Administration of Justice',
    'Administrative and Support Services', 'Advertising Services',
    'Agricultural Chemical Manufacturing', 'Agriculture',
    'Agriculture, Construction, Mining Machinery Manufacturing',
    'Air, Water, and Waste Program Management', 'Airlines and Aviation',
    'Alternative Dispute Resolution', 'Alternative Medicine', 'Ambulance Services',
    'Animation and Post-production', 'Apparel Manufacturing',
    'Appliances, Electrical, and Electronics Manufacturing', 'Architecture and Planning',
    'Armed Forces', 'Artificial Rubber and Synthetic Fiber Manufacturing', 'Artists and Writers',
    'Audio and Video Equipment Manufacturing', 'Automation Machinery Manufacturing',
    'Aviation and Aerospace Component Manufacturing', 'Banking', 'Beverage Manufacturing',
    'Biotechnology Research', 'Blockchain Services', 'Blogs', 'Book and Periodical Publishing',
    'Book Publishing', 'Breweries', 'Broadcast Media Production and Distribution',
    'Building Construction', 'Building Finishing Contractors', 'Building Materials',
    'Building Structure and Exterior Contractors', 'Business Consulting and Services',
    'Business Content', 'Business Supplies and Equipment', 'Capital Markets', 'Caterers',
    'Chemical Manufacturing', 'Chiropractors', 'Civic and Social Organizations',
    'Civil Engineering', 'Commercial and Industrial Equipment Rental',
    'Commercial and Industrial Machinery Maintenance',
    'Commercial and Service Industry Machinery Manufacturing', 'Community Services',
    'Computer and Network Security', 'Computer Games', 'Computer Hardware Manufacturing',
    'Computer Networking Products', 'Computers and Electronics Manufacturing', 'Construction',
    'Construction Hardware Manufacturing', 'Consumer Goods Rental', 'Consumer Services',
    'Dairy Product Manufacturing', 'Dance Companies', 'Data Infrastructure and Analytics',
    'Data Security Software Products', 'Defense and Space Manufacturing', 'Dentists',
    'Design Services', 'Desktop Computing Software Products', 'E-Learning Providers', 'Education',
    'Education Administration Programs', 'Electric Lighting Equipment Manufacturing',
    'Electric Power Generation', 'Electric Power Transmission, Control, and Distribution',
    'Electrical Equipment Manufacturing', 'Emergency and Relief Services',
    'Entertainment Providers', 'Environmental Quality Programs', 'Environmental Services',
    'Equipment Rental Services', 'Events Services', 'Executive Office', 'Executive Offices',
    'Fabricated Metal Products', 'Facilities Services', 'Farming', 'Farming, Ranching, Forestry',
    'Fashion Accessories Manufacturing', 'Financial Services', 'Fine Art', 'Fine Arts Schools',
    'Fire Protection', 'Fisheries', 'Food and Beverage Manufacturing', 'Food and Beverage Retail',
    'Food and Beverage Services', 'Food Production', 'Footwear Manufacturing',
    'Freight and Package Transportation', 'Fundraising',
    'Furniture and Home Furnishings Manufacturing', 'Gambling Facilities and Casinos',
    'Glass Product Manufacturing', 'Glass, Ceramics and Concrete Manufacturing',
    'Golf Courses and Country Clubs', 'Government Administration', 'Government Relations Services',
    'Graphic Design', 'Health and Human Services', 'Higher Education',
    'Highway, Street, and Bridge Construction', 'Historical Sites', 'Holding Companies',
    'Home Health Care Services', 'Horticulture', 'Hospitality', 'Hospitals and Health Care',
    'Hotels and Motels', 'Household and Institutional Furniture Manufacturing',
    'Household Appliance Manufacturing', 'Housing and Community Development',
    'Human Resources Services', 'HVAC and Refrigeration Equipment Manufacturing',
    'Hydroelectric Power Generation', 'Individual and Family Services',
    'Industrial Machinery Manufacturing', 'Industry Associations', 'Information Services',
    'Insurance', 'Insurance Agencies and Brokerages', 'Interior Design', 'International Affairs',
    'International Trade and Development', 'Internet Marketplace Platforms', 'Internet News',
    'Internet Publishing', 'Investment Advice', 'Investment Banking', 'Investment Management',
    'IT Services and IT Consulting', 'IT System Custom Software Development',
    'IT System Data Services', 'IT System Design Services', 'IT System Operations and Maintenance',
    'IT System Testing and Evaluation', 'IT System Training and Support', 'Janitorial Services',
    'Landscaping Services', 'Language Schools', 'Law Enforcement', 'Law Practice',
    'Leasing Non-residential Real Estate', 'Leasing Residential Real Estate',
    'Leather Product Manufacturing', 'Legal Services', 'Legislative Offices', 'Libraries',
    'Loan Brokers', 'Machinery Manufacturing', 'Manufacturing', 'Maritime Transportation',
    'Market Research', 'Marketing Services', 'Measuring and Control Instrument Manufacturing',
    'Meat Products Manufacturing', 'Media and Telecommunications', 'Media Production',
    'Medical and Diagnostic Laboratories', 'Medical Equipment Manufacturing', 'Medical Practices',
    'Mental Health Care', 'Metalworking Machinery Manufacturing',
    'Military and International Affairs', 'Mining', 'Mobile Computing Software Products',
    'Mobile Food Services', 'Mobile Gaming Apps', 'Motor Vehicle Manufacturing',
    'Movies and Sound Recording', 'Movies, Videos, and Sound', 'Museums',
    'Museums, Historical Sites, and Zoos', 'Musicians', 'Nanotechnology Research',
    'Newspaper Publishing', 'Non-profit Organizations', 'Nonmetallic Mineral Mining',
    'Office Furniture and Fixtures Manufacturing', 'Oil and Gas', 'Oil, Gas, and Mining',
    'Online and Mail Order Retail', 'Online Audio and Video Media', 'Operations Consulting',
    'Outpatient Care Centers', 'Outsourcing and Offshoring Consulting',
    'Packaging and Containers Manufacturing', 'Paper and Forest Product Manufacturing',
    'Performing Arts', 'Performing Arts and Spectator Sports', 'Periodical Publishing',
    'Personal Care Product Manufacturing', 'Personal Care Services', 'Pet Services',
    'Pharmaceutical Manufacturing', 'Philanthropic Fundraising Services', 'Photography',
    'Physical, Occupational and Speech Therapists', 'Plastics and Rubber Product Manufacturing',
    'Plastics Manufacturing', 'Political Organizations', 'Primary and Secondary Education',
    'Primary Metal Manufacturing', 'Primary/Secondary Education', 'Printing Services',
    'Professional Organizations', 'Professional Services', 'Professional Training & Coaching',
    'Professional Training and Coaching', 'Public Assistance Programs', 'Public Health',
    'Public Policy Offices', 'Public Relations and Communications Services', 'Public Safety',
    'Rail Transportation', 'Railroad Equipment Manufacturing', 'Ranching', 'Real Estate',
    'Real Estate Agents and Brokers', 'Real Estate and Equipment Rental Services',
    'Recreational Facilities', 'Religious Institutions', 'Repair and Maintenance',
    'Research Services', 'Residential Building Construction', 'Restaurants', 'Retail',
    'Retail Apparel and Fashion', 'Retail Appliances, Electrical, and Electronic Equipment',
    'Retail Art Supplies', 'Retail Books and Printed News',
    'Retail Building Materials and Garden Equipment', 'Retail Florists',
    'Retail Furniture and Home Furnishings', 'Retail Gasoline', 'Retail Groceries',
    'Retail Health and Personal Care Products', 'Retail Luxury Goods and Jewelry',
    'Retail Motor Vehicles', 'Retail Office Equipment', 'Retail Office Supplies and Gifts',
    'Rubber Products Manufacturing', 'Satellite Telecommunications',
    'Securities and Commodity Exchanges', 'Security and Investigations',
    'Security Guards and Patrol Services', 'Security Systems Services',
    'Semiconductor Manufacturing', 'Services for the Elderly and Disabled', 'Shipbuilding',
    'Soap and Cleaning Product Manufacturing', 'Social Networking Platforms',
    'Software Development', 'Solar Electric Power Generation', 'Space Research and Technology',
    'Specialty Trade Contractors', 'Spectator Sports', 'Sporting Goods Manufacturing',
    'Sports and Recreation Instruction', 'Sports Teams and Clubs', 'Staffing and Recruiting',
    'Strategic Management Services', 'Technical and Vocational Training',
    'Technology, Information and Internet', 'Technology, Information and Media',
    'Telecommunications', 'Telephone Call Centers', 'Textile Manufacturing', 'Theater Companies',
    'Think Tanks', 'Tobacco Manufacturing', 'Translation and Localization',
    'Transportation Equipment Manufacturing', 'Transportation Programs',
    'Transportation, Logistics, Supply Chain and Storage', 'Travel Arrangements',
    'Truck Transportation', 'Trusts and Estates', 'Turned Products and Fastener Manufacturing',
    'Utilities', 'Utilities Administration', 'Vehicle Repair and Maintenance',
    'Venture Capital and Private Equity Principals', 'Veterinary Services',
    'Vocational Rehabilitation Services', 'Warehousing and Storage', 'Waste Collection',
    'Waste Treatment and Disposal', 'Wellness and Fitness Services', 'Wholesale',
    'Wholesale Alcoholic Beverages', 'Wholesale Building Materials',
    'Wholesale Chemical and Allied Products', 'Wholesale Computer Equipment',
    'Wholesale Food and Beverage', 'Wholesale Furniture and Home Furnishings',
    'Wholesale Hardware, Plumbing, Heating Equipment', 'Wholesale Import and Export',
    'Wholesale Luxury Goods and Jewelry', 'Wholesale Machinery',
    'Wholesale Motor Vehicles and Parts', 'Wholesale Paper Products',
    'Wholesale Petroleum and Petroleum Products', 'Wholesale Raw Farm Products',
    'Wholesale Recyclable Materials', 'Wind Electric Power Generation', 'Wineries',
    'Wireless Services', 'Wood Product Manufacturing', 'Writing and Editing',
    'Zoos and Botanical Gardens',
]

COMPANY_COUNTRY_OPTIONS = [
    'United Kingdom', 'United States', 'Canada', 'United Arab Emirates', 'Afghanistan', 'Andorra',
    'Antigua and Barbuda', 'Anguilla', 'Albania', 'Armenia', 'Angola', 'Antarctica', 'Argentina',
    'American Samoa', 'Austria', 'Australia', 'Aruba', 'Åland Islands', 'Azerbaijan',
    'Bosnia and Herzegovina', 'Barbados', 'Bangladesh', 'Belgium', 'Burkina Faso', 'Bulgaria',
    'Bahrain', 'Burundi', 'Benin', 'Saint Barthélemy', 'Bermuda', 'Brunei Darussalam', 'Bolivia',
    'Bonaire', 'Brazil', 'Bahamas', 'Bhutan', 'Botswana', 'Belarus', 'Belize',
    'Cocos (Keeling) Islands', 'Congo DR', 'Central African Republic', 'Congo', 'Switzerland',
    "Côte d'Ivoire", 'Cook Islands', 'Chile', 'Cameroon', 'China', 'Colombia', 'Costa Rica',
    'Cuba', 'Cape Verde', 'Curaçao', 'Cyprus', 'Czech Republic', 'Germany', 'Djibouti', 'Denmark',
    'Dominica', 'Dominican Republic', 'Algeria', 'Ecuador', 'Estonia', 'Egypt', 'Western Sahara',
    'Eritrea', 'Spain', 'Ethiopia', 'Finland', 'Fiji', 'Falkland Islands', 'Micronesia',
    'Faroe Islands', 'France', 'Gabon', 'Grenada', 'Georgia', 'French Guiana', 'Guernsey', 'Ghana',
    'Gibraltar', 'Greenland', 'The Gambia', 'Guinea', 'Guadeloupe', 'Equatorial Guinea', 'Greece',
    'Guatemala', 'Guam', 'Guinea-Bissau', 'Guyana', 'Hong Kong', 'Honduras', 'Croatia', 'Haiti',
    'Hungary', 'Indonesia', 'Ireland', 'Israel', 'Isle of Man', 'India',
    'British Indian Ocean Territory', 'Iraq', 'Iran', 'Iceland', 'Italy', 'Jersey', 'Jamaica',
    'Jordan', 'Japan', 'Kenya', 'Kyrgyzstan', 'Cambodia', 'Kiribati', 'Comoros',
    'Saint Kitts and Nevis', 'North Korea', 'South Korea', 'Kuwait', 'Cayman Islands',
    'Kazakhstan', 'Laos', 'Lebanon', 'Saint Lucia', 'Liechtenstein', 'Sri Lanka', 'Liberia',
    'Lesotho', 'Lithuania', 'Luxembourg', 'Latvia', 'Libya', 'Morocco', 'Monaco', 'Moldova',
    'Montenegro', 'Saint Martin', 'Madagascar', 'Marshall Islands', 'North Macedonia', 'Mali',
    'Myanmar', 'Mongolia', 'Macao', 'Northern Mariana Islands', 'Martinique', 'Mauritania',
    'Montserrat', 'Malta', 'Mauritius', 'Maldives', 'Malawi', 'Mexico', 'Malaysia', 'Mozambique',
    'Namibia', 'New Caledonia', 'Niger', 'Norfolk Island', 'Nigeria', 'Nicaragua', 'Netherlands',
    'Norway', 'Nepal', 'Nauru', 'Niue', 'New Zealand', 'Oman', 'Panama', 'Peru',
    'French Polynesia', 'Papua New Guinea', 'Philippines', 'Pakistan', 'Poland',
    'Saint Pierre and Miquelon', 'Pitcairn Islands', 'Puerto Rico', 'Palestine', 'Portugal',
    'Palau', 'Paraguay', 'Qatar', 'Réunion', 'Romania', 'Serbia', 'Russia', 'Rwanda',
    'Saudi Arabia', 'Solomon Islands', 'Seychelles', 'Sudan', 'Sweden', 'Singapore',
    'Saint Helena Ascension and Tristan da Cunha', 'Slovenia', 'Svalbard and Jan Mayen',
    'Slovakia', 'Sierra Leone', 'San Marino', 'Senegal', 'Somalia', 'Suriname', 'South Sudan',
    'São Tomé and Príncipe', 'El Salvador', 'Sint Maarten', 'Syria', 'Eswatini',
    'Turks and Caicos Islands', 'Chad', 'French Southern Territories', 'Togo', 'Thailand',
    'Tajikistan', 'Timor-Leste', 'Turkmenistan', 'Tunisia', 'Tonga', 'Turkey',
    'Trinidad and Tobago', 'Tuvalu', 'Taiwan', 'Tanzania', 'Ukraine', 'Uganda', 'Uruguay',
    'Uzbekistan', 'Vatican City', 'Saint Vincent and the Grenadines', 'Venezuela',
    'British Virgin Islands', 'U.S. Virgin Islands', 'Vietnam', 'Vanuatu', 'Wallis and Futuna',
    'Samoa', 'Yemen', 'Mayotte', 'South Africa', 'Zambia', 'Zimbabwe',
]

# ── Lookup helpers ────────────────────────────────────────────────────────────

SENIORITY_VALUES = [v for v, _ in SENIORITY_OPTIONS]

_INDUSTRY_BY_LOWER = {v.lower(): v for v in INDUSTRY_OPTIONS}
_COUNTRY_BY_LOWER = {v.lower(): v for v in COMPANY_COUNTRY_OPTIONS}


def match_industry(value):
    """Return the actor's exact industry spelling for a user-typed value."""
    return _INDUSTRY_BY_LOWER.get((value or '').strip().lower())


def match_country(value):
    """Return the actor's exact country spelling for a user-typed value."""
    return _COUNTRY_BY_LOWER.get((value or '').strip().lower())
