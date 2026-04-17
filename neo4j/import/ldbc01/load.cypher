CREATE CONSTRAINT entity_qm_id IF NOT EXISTS
FOR (n:Entity) REQUIRE n.qm_id IS UNIQUE;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_comment.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`comment` {
            qm_id: row.qm_id,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_forum.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`forum` {
            qm_id: row.qm_id,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_organisation.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`organisation` {
            qm_id: row.qm_id,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_person.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`person` {
            qm_id: row.qm_id,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_place.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`place` {
            qm_id: row.qm_id,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_post.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`post` {
            qm_id: row.qm_id,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_tag.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`tag` {
            qm_id: row.qm_id,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/nodes_tagclass.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`tagclass` {
            qm_id: row.qm_id,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `iid`: CASE WHEN row.iid = '' THEN NULL ELSE toInteger(row.iid) END,
        `oid`: CASE WHEN row.oid = '' THEN NULL ELSE toInteger(row.oid) END
    })
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_containerOf.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`containerOf`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasCreator.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasCreator`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasInterest.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasInterest`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasMember.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasMember`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasModerator.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasModerator`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasTag.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasTag`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_hasType.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`hasType`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_isLocatedIn.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`isLocatedIn`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_isPartOf.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`isPartOf`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_isSubclassOf.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`isSubclassOf`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_knows.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`knows`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_likes.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`likes`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_replyOf.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`replyOf`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_studyAt.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`studyAt`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc01/relationships_workAt.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`workAt`]->(to)
} IN TRANSACTIONS OF 1000 ROWS;
