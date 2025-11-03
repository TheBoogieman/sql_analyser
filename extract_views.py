import teradatasql
import os

# Connection
con = teradatasql.connect(
    host='*',
    user='*',
    password='*',
    logmech="LDAP"
)

views = ['EMPLOYEE',
'REF_PAY_GRADE',
'EMP_ORG_HIERARCHY_SNAPSHOT',
'POL_LOCATIONS',
'EMPLOYEE_COST_BREAKDOWN',
'REF_HED_CD',
'SYS_CALENDAR',
'RECORD_OF_EMPLOYMENT',
'REF_LEAVING_REASON']
os.makedirs('output', exist_ok=True)

for view in views:
    query = f"SHOW VIEW {view};"
    try:
        with con.cursor() as cur:
            cur.execute(query)
            sql_text = ''.join(row[0] for row in cur.fetchall())

        # Save output if successful
        output_path = f"output/{view}.sql"
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(sql_text)

        print(f"✅ Extracted {view}")

    except teradatasql.OperationalError as e:
        # Catch "object not a view" or permission errors
        error_msg = str(e)
        print(f"⚠️ Skipping {view}: {error_msg}")

    except Exception as e:
        # Catch anything unexpected
        print(f"❌ Unexpected error with {view}: {e}")

print("✅ All views extracted to /output folder.")
