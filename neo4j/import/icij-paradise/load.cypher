LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/nodes_Address.csv' AS row
CREATE (n:Address {qm_id: row.qm_id})
SET n.address = row.address, n.countries = row.countries, n.country_codes = row.country_codes, n.labels_n = row.labels_n, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/nodes_Entity.csv' AS row
CREATE (n:Entity {qm_id: row.qm_id})
SET n.countries = row.countries, n.country_codes = row.country_codes, n.ibcRUC = row.ibcRUC, n.incorporation_date = row.incorporation_date, n.jurisdiction = row.jurisdiction, n.jurisdiction_description = row.jurisdiction_description, n.labels_n = row.labels_n, n.name = row.name, n.node_id = row.node_id, n.service_provider = row.service_provider, n.sourceID = row.sourceID, n.type = row.type, n.valid_until = row.valid_until, n.closed_date = row.closed_date, n.status = row.status, n.company_type = row.company_type, n.address = row.address, n.note = row.note;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/nodes_Other.csv' AS row
CREATE (n:Other {qm_id: row.qm_id})
SET n.labels_n = row.labels_n, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until, n.countries = row.countries, n.country_codes = row.country_codes, n.jurisdiction = row.jurisdiction, n.jurisdiction_description = row.jurisdiction_description, n.status = row.status, n.note = row.note;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/nodes_Intermediary.csv' AS row
CREATE (n:Intermediary {qm_id: row.qm_id})
SET n.labels_n = row.labels_n, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until, n.countries = row.countries, n.country_codes = row.country_codes;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/nodes_Officer.csv' AS row
CREATE (n:Officer {qm_id: row.qm_id})
SET n.countries = row.countries, n.country_codes = row.country_codes, n.labels_n = row.labels_n, n.name = row.name, n.node_id = row.node_id, n.sourceID = row.sourceID, n.valid_until = row.valid_until, n.note = row.note;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_REGISTERED_ADDRESS.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:REGISTERED_ADDRESS]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_OFFICER_OF.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:OFFICER_OF]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2, r.end_date = row.end_date, r.start_date = row.start_date;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_CONNECTED_TO.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:CONNECTED_TO]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_INTERMEDIARY_OF.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:INTERMEDIARY_OF]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_SAME_NAME_AS.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:SAME_NAME_AS]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;

LOAD CSV WITH HEADERS FROM 'file:///import/icij-paradise/relationships_SAME_ID_AS.csv' AS row
MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})
CREATE (a)-[r:SAME_ID_AS]->(b)
SET r.sourceID_2 = row.sourceID_2, r.valid_until_2 = row.valid_until_2;
