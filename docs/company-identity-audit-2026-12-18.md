# Company identity audit and pilot

Date: December 18, 2026. Workspace: 21 & Vine (production).

## Inventory

- 1,745 directory companies; 694 existing profiles at the audit snapshot.
- 1,051 companies currently represented only by contact employer names.
- 628 SEC identifiers need independent identity review; this flag is not a finding that all 628 are incorrect.
- 7 companies lack a usable company domain in the imported company-domain fields.
- 1 established identity conflict: Ardian.

## Pilot results

Ten companies were researched. Seven now have source-backed associated legal entities displayed on their production profiles. Six of those associations include a GLEIF registration corroborated with an independent registration-number source. TPG has a source-backed issuer name, but its GLEIF registration remains unassigned. No primary company LEI or contact employer was assigned by this pilot.

| Company | Verified scope | Registration evidence |
|---|---|---|
| Apollo Global Management | [Listed group entity](https://ir.apollo.com/sec-filings/content/0001858681-26-000013/apo-20251231.htm) | [254900LMFT1CY9IYB476](https://find-and-update.company-information.service.gov.uk/company/16746089/persons-with-significant-control) |
| Blackstone | [Group entity named in website terms](https://www.blackstone.com/legal/) | [5299004LW4QWGZUB8Y96](https://conseil-concurrence.ma/en/press-release-from-the-competition-council-regarding-the-economic-concentration-project-concerning-the-indirect-exclusive-takeover-of-the-companies-senior-plc-and-aeroflow-t/) |
| KKR | [Investor relations entity](https://ir.kkr.com/) | [54930013V5I303TF9571](https://find-and-update.company-information.service.gov.uk/company/03657682/persons-with-significant-control) |
| The Carlyle Group | [Group entity named in website privacy notice](https://www.carlyle.com/notices-and-disclaimers) | [529900NGGVF94UK6PG95](https://find-and-update.company-information.service.gov.uk/company/07271824/persons-with-significant-control) |
| Bain Capital | Further research required | Initial GLEIF query did not establish an exact entity |
| Oaktree Capital Management | Further research required | Initial GLEIF query did not establish an exact entity |
| Ares Management | Further research required | Initial GLEIF query did not establish an exact entity |
| BlackRock | [Ultimate group holding company](https://www.blackrock.com/gls-download/literature/annual-report/blackrock-gis-en-gb-annual-report-2026.pdf) | [529900VBK42Y5HHRMD23](https://find-and-update.company-information.service.gov.uk/company/00951043/persons-with-significant-control) |
| TPG | [Listed group entity](https://www.sec.gov/Archives/edgar/data/1880661/000188066126000011/tpg-20251231.htm) | [Not independently corroborated](https://www.sec.gov/Archives/edgar/data/1880661/000188066126000011/tpg-20251231.htm) |
| Ardian | [Website legal operator](https://www.ardian.com/legal) | [549300VYZF885BRODS38](https://www.ardian.com/legal) |

Ardian remains a conflict despite its documented website operator: Ardian France is disclosed by ardian.com, while the prior SEC match and Menlo Park address belong to a historical medical-device company. The incorrect imported address was withdrawn, the SEC sync was paused, and the audit trail was retained. Neither entity is asserted to employ the CRM contacts.

## Production changes

- Registration Info displays associated entities with explicit roles, source links, entity-specific addresses and registration data.
- Website legal-name and registration-number matches are retained as research candidates; they cannot automatically become a primary company identity.
- The audit includes contact-only companies, domain conflicts, missing domains and legacy SEC matches.
- Candidates, existing curated fields, verified associations and unresolved conflicts remain distinct. Existing financial fields and employee locations are preserved.

## Wider research pass

A background candidate-research pass is running for the remaining workspace companies. It discovers bounded official website legal disclosures and GLEIF candidates. It does not silently assign primary legal identities. This is a research pass, not a claim that every company or financial field has been verified.

The background process runs in the production web container; a future deployment or container replacement can interrupt it. Research state is saved after each company, so the command can resume without repeating completed records. There is no recurring schedule configured.

## Remaining work

- Independently reconcile each legacy SEC identifier before treating its address or filing activity as a confirmed company fact.
- Extend registry coverage and source discovery for companies without accessible legal disclosures or GLEIF records.
- Verify group, regional entity and employer relationships separately; a group website does not identify every employee legal employer.
- Resolve three pilot companies still needing research: Bain Capital, Oaktree Capital Management and Ares Management.
- Financial amounts require separate financial sources; this identity pass does not supply valuation, AUM or revenue.

Validation: 40 focused tests passed; production deployment reached SUCCESS; all seven enriched pilot profiles returned HTTP 200 and displayed scoped entity information.
