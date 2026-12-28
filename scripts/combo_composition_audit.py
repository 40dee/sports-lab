        through_date_pacific=cutoff,
        singles=[dict(tier=tier, bucket=bucket, direction=side, **summary(results))
                 for (tier, bucket, side), results in sorted(singles.items())],
        goblin_eligible_less=sum(row['Pick'] == 'LESS' for row in goblin),
        goblin_eligible_reb_less=sum(row['Pick'] == 'LESS' and prop_family(row['Stat']) == 'REB'
                                    for row in goblin),
        sharp=[dict(bucket=label, scored_side=basis, direction=side, **summary(results))
               for (label, basis, side), results in sorted(sharp.items())],
        standard_track_combos=[dict(size=size, direction=side, leg_tier=tier, **summary(results))
                               for (size, side, tier), results in sorted(directions.items())],
        combo_composition=[dict(size=size, direction=side, leg_tier=tier, flag=flag,
                                legs_with_flag=count, **summary(results))
                           for (size, side, tier, flag, count), results in sorted(composition.items())],
        shadows=shadows,
        shadow_saved_counts=dict(shadow_hybrid=len(ghost), shadow_mc_v2_forecasts=len(v2)),
        shadow_comparison_exclusions=dict(invalid=invalid, before_comparison_cutoff=historical),
        notes=['Composition flags can overlap. Each flag is tabulated separately by leg count.',
               'Standard track is the stored combo namespace. Leg tier is computed from saved legs.',
               'Combo rates use saved ALL_HIT and MISSED states. No combo Brier is inferred.',
               'Shadow namespace counts cover all saved dates. Scored rows use the cutoff.',
               'Shadow comparison exclusions include the analytical comparison rows.'],
    )


def main():
    cutoff = os.environ.get('AUDIT_THROUGH_DATE') or datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
    cutoff = date.fromisoformat(cutoff).isoformat()
    reader = TursoReader(os.environ['TURSO_DATABASE_URL'], os.environ['TURSO_READ_ONLY_TOKEN'])
    try:
        report = audit(reader, cutoff)
    except Exception:
        # Logs are public. A parser or network exception can contain a record or endpoint.
        raise SystemExit('Read-only audit failed during data loading or aggregation.') from None
    Path('combo-composition-summary.json').write_text(
        json.dumps(report, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print('Aggregate audit summary generated.')


if __name__ == '__main__':
    main()
