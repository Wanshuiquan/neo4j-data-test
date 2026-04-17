CREATE CONSTRAINT entity_qm_id IF NOT EXISTS
FOR (n:Entity) REQUIRE n.qm_id IS UNIQUE;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Forum.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Forum` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `title`: CASE WHEN row.title = '' THEN NULL ELSE row.title END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Message.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Message` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `content`: CASE WHEN row.content = '' THEN NULL ELSE row.content END,
        `length`: CASE WHEN row.length = '' THEN NULL ELSE toInteger(row.length) END,
        `locationIP`: CASE WHEN row.locationIP = '' THEN NULL ELSE row.locationIP END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END,
        `browserUsed`: CASE WHEN row.browserUsed = '' THEN NULL ELSE row.browserUsed END,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Organisation.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Organisation` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Person.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Person` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `locationIP`: CASE WHEN row.locationIP = '' THEN NULL ELSE row.locationIP END,
        `browserUsed`: CASE WHEN row.browserUsed = '' THEN NULL ELSE row.browserUsed END,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `speaks`: CASE WHEN row.speaks = '' THEN NULL ELSE row.speaks END,
        `email`: CASE WHEN row.email = '' THEN NULL ELSE row.email END,
        `firstName`: CASE WHEN row.firstName = '' THEN NULL ELSE row.firstName END,
        `lastName`: CASE WHEN row.lastName = '' THEN NULL ELSE row.lastName END,
        `birthday`: CASE WHEN row.birthday = '' THEN NULL ELSE toInteger(row.birthday) END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END,
        `gender`: CASE WHEN row.gender = '' THEN NULL ELSE row.gender END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Place.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Place` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Post.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Post` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `content`: CASE WHEN row.content = '' THEN NULL ELSE row.content END,
        `locationIP`: CASE WHEN row.locationIP = '' THEN NULL ELSE row.locationIP END,
        `language`: CASE WHEN row.language = '' THEN NULL ELSE row.language END,
        `browserUsed`: CASE WHEN row.browserUsed = '' THEN NULL ELSE row.browserUsed END,
        `creationDate`: CASE WHEN row.creationDate = '' THEN NULL ELSE toInteger(row.creationDate) END,
        `length`: CASE WHEN row.length = '' THEN NULL ELSE toInteger(row.length) END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END,
        `imageFile`: CASE WHEN row.imageFile = '' THEN NULL ELSE row.imageFile END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_Tag.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`Tag` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_TagClass.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`TagClass` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/nodes_University.csv' AS row
    WITH row
    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''
    CREATE (n:Entity:`University` {
            qm_id: row.qm_id,
        `id`: CASE WHEN row.id = '' THEN NULL ELSE toInteger(row.id) END,
        `name`: CASE WHEN row.name = '' THEN NULL ELSE row.name END,
        `uid`: CASE WHEN row.uid = '' THEN NULL ELSE toInteger(row.uid) END
    })
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_CONTAINER_OF.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`CONTAINER_OF`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_CREATOR.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_CREATOR`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_INTEREST.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_INTEREST`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_MEMBER.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_MEMBER`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_MODERATOR.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_MODERATOR`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_TAG.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_TAG`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_HAS_TYPE.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`HAS_TYPE`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_IS_LOCATED_IN.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`IS_LOCATED_IN`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_IS_PART_OF.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`IS_PART_OF`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_IS_SUBCLASS_OF.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`IS_SUBCLASS_OF`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_KNOWS.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`KNOWS`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_LIKES.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`LIKES`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_REPLY_OF.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`REPLY_OF`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_STUDY_AT.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`STUDY_AT`]->(to)
} IN TRANSACTIONS OF 200 ROWS;

CALL {
    LOAD CSV WITH HEADERS FROM 'file:///ldbc10/relationships_WORK_AT.csv' AS row
    WITH row
    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL
    MATCH (from:Entity {qm_id: row.from_qm_id})
    MATCH (to:Entity {qm_id: row.to_qm_id})
    CREATE (from)-[:`WORK_AT`]->(to)
} IN TRANSACTIONS OF 200 ROWS;
