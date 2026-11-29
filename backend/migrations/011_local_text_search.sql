-- Local OCR needs no document schema change. Index conservative Arabic normalization.
CREATE INDEX IF NOT EXISTS ix_documents_normalized_fts ON documents USING gin (to_tsvector('simple', lower(translate(translate(coalesce(extracted_text, ''), 'أإآٱى٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', 'ااااي01234567890123456789'), 'ـًٌٍؘَؙُؚِّْٰٕٖٜٟؐؑؒؓؔؕؖؗٓٔٗ٘ٙٚٛٝٞۖۗۘۙۚۛۜ۝۞ۣ۟۠ۡۢۤۥۦۧۨ۩۪ۭ۫۬', ''))));
