"""The library's templates as they were (calc_library.TEMPLATES before their latest change): each key's earlier
definitions, as calc_library.definition gave them at each commit that changed one (generated from git history,
review 5 of 8d8bd24). A calc installed from an earlier template and never edited matches one of these, and is
upgraded to the current template (calc_library.upgrade); one that matches none was edited by its owner, and is
left as it is.

Add the outgoing definition here whenever a template changes, or installs of it are no longer upgraded.
"""

# fmt: off
PAST = {'econ_hours': [{'date': '2026-12-23',
                 'definition': {'description': 'Hours a day the supply fan ran with the outside air damper open past '
                                               'min_open (25 % unless changed): the economizer bringing in outside '
                                               'air. None for weeks of mild weather is a damper stuck at its '
                                               'minimum.',
                                'expr': "f = pd.concat({'fan': fan, 'oad': oad}, "
                                        'axis=1).sort_index().ffill(limit=4)\n'
                                        "x = (f['fan'].gt(0.5) & f['oad'].gt(min_open)).astype(float)\n"
                                        'held = x.index.to_series().diff().dt.total_seconds().clip(upper=3600) / '
                                        '3600\n'
                                        "result = (x.shift() * held).resample('1D').sum()",
                                'fold': 'expr',
                                'inputs': {'fan': {'filter': 'discharge and air and fan and run and sensor'},
                                           'oad': {'filter': 'outside and air and damper and cmd', 'unit': '%'}},
                                'interval': '1day',
                                'name': 'AHU economizer free-cooling hours a day',
                                'params': {'min_open': {'default': 25,
                                                        'doc': 'the damper counts as economizing above this (set it '
                                                               'above the minimum position)',
                                                        'max': 100,
                                                        'min': 0,
                                                        'type': 'number',
                                                        'unit': '%'}},
                                'precision': 2,
                                'shape': 'series',
                                'targets': 'ahu and equip',
                                'unit': 'hr'},
                 'rev': '8152070'}],
 'fan_run_hours': [{'date': '2026-12-23',
                    'definition': {'description': 'Hours a day the supply fan ran, from its run status. Against the '
                                                  "schedule's hours, it shows a unit left on overnight or at "
                                                  'weekends.',
                                   'expr': 'x = fan.astype(float).gt(0.5).astype(float)\n'
                                           'held = x.index.to_series().diff().dt.total_seconds().clip(upper=3600) / '
                                           '3600\n'
                                           "result = (x.shift() * held).resample('1D').sum()",
                                   'fold': 'expr',
                                   'inputs': {'fan': {'filter': 'discharge and air and fan and run and sensor'}},
                                   'interval': '1day',
                                   'name': 'AHU fan run hours a day',
                                   'precision': 2,
                                   'shape': 'series',
                                   'targets': 'ahu and equip',
                                   'unit': 'hr'},
                    'rev': '8152070'}],
 'heat_valve_cycles': [{'date': '2026-12-23',
                        'definition': {'description': 'How many times a day the heating valve opened past open_above '
                                                      '(5 % unless changed). A few a day is normal; one exactly '
                                                      'every working day through warm weather is a valve held open.',
                                       'expr': 'opened = valve.gt(open_above).astype(float).diff().clip(lower=0)\n'
                                               "result = opened.resample('1D').sum()",
                                       'fold': 'expr',
                                       'inputs': {'valve': {'filter': 'heat and valve and cmd', 'unit': '%'}},
                                       'interval': '1day',
                                       'name': 'AHU heating valve openings a day',
                                       'params': {'open_above': {'default': 5,
                                                                 'doc': 'the valve counts as open above this',
                                                                 'max': 100,
                                                                 'min': 0,
                                                                 'type': 'number',
                                                                 'unit': '%'}},
                                       'precision': 0,
                                       'shape': 'series',
                                       'targets': 'ahu and equip'},
                        'rev': '8152070'},
                       {'date': '2026-12-23',
                        'definition': {'description': 'How many times a day the heating valve opened past open_above '
                                                      '(5 % unless changed). A few a day is normal; one exactly '
                                                      'every working day through warm weather is a valve held open.',
                                       'expr': 'opened = '
                                               'valve.astype(float).gt(open_above).astype(float).where(valve.notna()).dropna().diff().clip(lower=0)\n'
                                               "result = opened.resample('1D').sum()",
                                       'fold': 'expr',
                                       'inputs': {'valve': {'filter': 'heat and valve and cmd', 'unit': '%'}},
                                       'interval': '1day',
                                       'name': 'AHU heating valve openings a day',
                                       'params': {'open_above': {'default': 5,
                                                                 'doc': 'the valve counts as open above this',
                                                                 'max': 100,
                                                                 'min': 0,
                                                                 'type': 'number',
                                                                 'unit': '%'}},
                                       'precision': 0,
                                       'shape': 'series',
                                       'targets': 'ahu and equip'},
                        'rev': '5eb0259'}],
 'meter_kwh': [{'date': '2026-12-23',
                'definition': {'description': "Each electric meter's kWh per site-local day, from its energy "
                                              "register (the register's rise; a reset is not counted as negative "
                                              'use). A KPI: summed to the site and the portfolio.',
                               'expr': "result = e.diff().clip(lower=0).resample('1D').sum()",
                               'fold': 'expr',
                               'inputs': {'e': {'filter': 'elec and energy and sensor', 'unit': 'kWh'}},
                               'kpi': {'better': 'lower', 'rollup': 'sum'},
                               'name': 'Meter kWh a day',
                               'precision': 1,
                               'shape': 'kpi',
                               'targets': 'elec and meter and equip',
                               'unit': 'kWh'},
                'rev': '8152070'},
               {'date': '2026-12-23',
                'definition': {'description': "Each electric meter's kWh per site-local day, from its energy "
                                              "register (the register's rise; a reset is not counted as negative "
                                              'use). A KPI: summed to the site and the portfolio. Submeters '
                                              "(submeterOf) are left out, so a site's sum doesn't count them twice.",
                               'expr': "result = e.diff().clip(lower=0).resample('1D').sum()",
                               'fold': 'expr',
                               'inputs': {'e': {'filter': 'elec and energy and sensor', 'unit': 'kWh'}},
                               'kpi': {'better': 'lower', 'rollup': 'sum'},
                               'name': 'Meter kWh a day',
                               'precision': 1,
                               'shape': 'kpi',
                               'targets': 'elec and meter and equip and not submeterOf',
                               'unit': 'kWh'},
                'rev': '5eb0259'},
               {'date': '2026-12-24',
                'definition': {'description': "Each electric meter's kWh per site-local day, from its energy "
                                              "register (the register's rise; a reset is not counted as negative "
                                              'use). A KPI: summed to the site and the portfolio. Submeters '
                                              "(submeterOf) are left out, so a site's sum doesn't count them twice.",
                               'expr': 'rise = e.diff().clip(lower=0)\n'
                                       'rise.index = pd.DatetimeIndex(e.index.to_series().shift(1))  # the '
                                       "interval's start: the reading before\n"
                                       "result = rise.iloc[1:].resample('1D').sum()",
                               'fold': 'expr',
                               'inputs': {'e': {'filter': 'elec and energy and sensor', 'unit': 'kWh'}},
                               'kpi': {'better': 'lower', 'rollup': 'sum'},
                               'name': 'Meter kWh a day',
                               'precision': 1,
                               'shape': 'kpi',
                               'targets': 'elec and meter and equip and not submeterOf',
                               'unit': 'kWh'},
                'rev': '65a6f5f'},
               {'date': '2026-12-24',
                'definition': {'description': "Each electric meter's kWh per site-local day, from its energy "
                                              "register (the register's rise; a reset is not counted as negative "
                                              'use), each rise on the day of the reading that closes it, as the '
                                              'Energy view books it; a day with a gap is not whole. A KPI: summed to '
                                              'the site and the portfolio. Submeters (submeterOf) are left out, so a '
                                              "site's sum doesn't count them twice.",
                               'expr': 'result = rise_days(e)',
                               'fold': 'expr',
                               'inputs': {'e': {'filter': 'elec and energy and sensor', 'unit': 'kWh'}},
                               'kpi': {'better': 'lower', 'rollup': 'sum'},
                               'name': 'Meter kWh a day',
                               'precision': 1,
                               'quality': {'min_coverage': 0.999},
                               'shape': 'kpi',
                               'targets': 'elec and meter and equip and not submeterOf',
                               'unit': 'kWh'},
                'rev': 'd4d6e6c'}],
 'meter_peak_kw': [{'date': '2026-12-23',
                    'definition': {'description': "Each electric meter's highest demand reading in the site-local "
                                                  'day. A KPI that keeps the worst (highest) day over a period: the '
                                                  "period's peak. Across sites it is the highest site's peak, not "
                                                  "the coincident one (that is on the KPIs page's peak).",
                                   'expr': 'kw',
                                   'fold': 'max',
                                   'inputs': {'kw': {'filter': 'elec and power and sensor', 'unit': 'kW'}},
                                   'kpi': {'better': 'lower', 'rollup': 'worst'},
                                   'name': 'Meter peak kW a day',
                                   'precision': 1,
                                   'shape': 'kpi',
                                   'targets': 'elec and meter and equip',
                                   'unit': 'kW'},
                    'rev': '8152070'}],
 'starts_a_day': [{'date': '2026-12-23',
                   'definition': {'description': 'How many times a day the chiller or boiler started (its run status '
                                                 'went from off to on). Dozens a day is short cycling: compressor '
                                                 'and burner wear.',
                                  'expr': 'started = run.astype(float).gt(0.5).astype(float).diff().clip(lower=0)\n'
                                          "result = started.resample('1D').sum()",
                                  'fold': 'expr',
                                  'inputs': {'run': {'filter': 'run and sensor'}},
                                  'interval': '1day',
                                  'name': 'Chiller and boiler starts a day',
                                  'precision': 0,
                                  'shape': 'series',
                                  'targets': '(chiller or boiler) and equip'},
                   'rev': '8152070'},
                  {'date': '2026-12-23',
                   'definition': {'description': 'How many times a day the chiller or boiler started (its run status '
                                                 'went from off to on). Dozens a day is short cycling: compressor '
                                                 'and burner wear.',
                                  'expr': 'started = '
                                          'run.astype(float).gt(0.5).astype(float).where(run.notna()).dropna().diff().clip(lower=0)\n'
                                          "result = started.resample('1D').sum()",
                                  'fold': 'expr',
                                  'inputs': {'run': {'filter': 'run and sensor'}},
                                  'interval': '1day',
                                  'name': 'Chiller and boiler starts a day',
                                  'precision': 0,
                                  'shape': 'series',
                                  'targets': '(chiller or boiler) and equip'},
                   'rev': '5eb0259'}],
 'zone_comfort': [{'date': '2026-12-23',
                   'definition': {'description': "The share of the day's occupied time the zone was within band (2 "
                                                 '°F unless changed) of its setpoint, in 15-minute steps. Time with '
                                                 "no zone reading isn't counted either way; a day with no occupied "
                                                 'time has no value.',
                                  'expr': "f = pd.concat({'t': zat, 'sp': sp, 'occ': occ}, "
                                          "axis=1).resample('15min').mean()\n"
                                          "f[['sp', 'occ']] = f[['sp', 'occ']].ffill(limit=4)\n"
                                          "ok = (f['t'] - "
                                          "f['sp']).abs().le(band).astype(float).where(f['t'].notna())\n"
                                          "result = ok.where(f['occ'].gt(0.5)).resample('1D').mean() * 100",
                                  'fold': 'expr',
                                  'inputs': {'occ': {'filter': 'occupied and sensor'},
                                             'sp': {'filter': 'zone and air and temp and sp', 'unit': '°F'},
                                             'zat': {'filter': 'zone and air and temp and sensor', 'unit': '°F'}},
                                  'interval': '1day',
                                  'name': 'Zone comfort, % of occupied time in band',
                                  'params': {'band': {'default': 2,
                                                      'doc': 'how far from setpoint still counts as comfortable',
                                                      'max': 20,
                                                      'min': 0,
                                                      'type': 'number',
                                                      'unit': 'Δ°F'}},
                                  'precision': 1,
                                  'shape': 'series',
                                  'targets': 'vav and equip',
                                  'unit': '%'},
                   'rev': '8152070'}]}
# fmt: on
