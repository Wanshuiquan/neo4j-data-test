CREATE CONSTRAINT entity_qm_id IF NOT EXISTS
FOR (n:Entity) REQUIRE n.qm_id IS UNIQUE;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///soc-pokec/nodes_people.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`people` {
            qm_id: row.qm_id,
        `public`: CASE WHEN row.public = '' THEN NULL ELSE toInteger(row.public) END,
        `completion_percentage`: CASE WHEN row.completion_percentage = '' THEN NULL ELSE toInteger(row.completion_percentage) END,
        `gender`: CASE WHEN row.gender = '' THEN NULL ELSE toFloat(row.gender) END,
        `region`: CASE WHEN row.region = '' THEN NULL ELSE row.region END,
        `AGE`: CASE WHEN row.AGE = '' THEN NULL ELSE toFloat(row.AGE) END,
        `last_login`: CASE WHEN row.last_login = '' THEN NULL ELSE row.last_login END,
        `registration`: CASE WHEN row.registration = '' THEN NULL ELSE row.registration END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///soc-pokec/relationships_Favorite.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`Favorite`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///soc-pokec/relationships_Follow.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`Follow`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///soc-pokec/relationships_FollowAnonymously.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`FollowAnonymously`]->(to)
} IN TRANSACTIONS OF 200 ROWS;
