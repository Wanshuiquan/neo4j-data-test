LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Entity.csv' AS row
CREATE (n:Entity {qm_id: row.qm_id})
SET n.address = row.address, n.countries = row.countries, n.country_codes = row.country_codes, n.ibcRUC = row.ibcRUC, n.inactivation_date = row.inactivation_date, n.incorporation_date = row.incorporation_date, n.internal_id = row.internal_id, n.jurisdiction = row.jurisdiction, n.jurisdiction_description = row.jurisdiction_description, n.name = row.name, n.node_id = row.node_id, n.original_name = row.original_name, n.service_provider = row.service_provider, n.sourceID = row.sourceID, n.status = row.status, n.struck_off_date = row.struck_off_date, n.valid_until = row.valid_until, n.former_name = row.former_name, n.note = row.note, n.company_type = row.company_type, n.dorm_date = row.dorm_date, n.tax_stat_description = row.tax_stat_description, n.closed_date = row.closed_date, n.type = row.type, n.company_number = row.company_number, n.entity_number = row.entity_number;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Address.csv' AS row
CREATE (n:Address {qm_id: row.qm_id})
SET n.address = row.address, n.countries = row.countries, n.country_codes = row.country_codes, n.icij_id = row.icij_id, n.node_id = row.node_id, n.original_address = row.original_address, n.sourceID = row.sourceID, n.valid_until = row.valid_until, n.name = row.name, n.note = row.note, n.addressID = row.addressID, n.country = row.country, n.country_code = row.country_code, n.status = row.status;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Intermediary.csv' AS row
CREATE (n:Intermediary {qm_id: row.qm_id})
SET n.address = row.address, n.countries = row.countries, n.country_codes = row.country_codes, n.internal_id = row.internal_id, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.status = row.status, n.valid_until = row.valid_until, n.note = row.note, n.registered_office = row.registered_office;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Officer.csv' AS row
CREATE (n:Officer {qm_id: row.qm_id})
SET n.countries = row.countries, n.country_codes = row.country_codes, n.icij_id = row.icij_id, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until, n.note = row.note, n.end_date = row.end_date, n.status = row.status;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Intermediary_Officer.csv' AS row
CREATE (n:Intermediary:Officer {qm_id: row.qm_id})
SET n.countries = row.countries, n.country_codes = row.country_codes, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/nodes_Other.csv' AS row
CREATE (n:Other {qm_id: row.qm_id})
SET n.closed_date = row.closed_date, n.incorporation_date = row.incorporation_date, n.jurisdiction = row.jurisdiction, n.jurisdiction_description = row.jurisdiction_description, n.name = row.name, n.node_id = row.node_id, n.note = row.note, n.sourceID = row.sourceID, n.type = row.type, n.valid_until = row.valid_until, n.struck_off_date = row.struck_off_date, n.countries = row.countries, n.country_codes = row.country_codes;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_registered_address.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:registered_address]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_officer_of.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:officer_of]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.start_date = row.start_date, r.valid_until_2 = row.valid_until_2, r.end_date_2 = row.end_date_2, r.status_2 = row.status_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_intermediary_of.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:intermediary_of]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2, r.start_date = row.start_date, r.end_date_2 = row.end_date_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_underlying.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:underlying]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_similar.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:similar]->(b)
SET r.link = row.link;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_as]->(b)
SET r.link = row.link;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_name_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_name_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_id_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_id_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_connected_to.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:connected_to]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_address_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_address_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_company_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_company_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_same_intermediary_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:same_intermediary_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_similar_company_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:similar_company_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-leak/relationships_probably_same_officer_as.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:probably_same_officer_as]->(b)
SET r.link = row.link, r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;
