// The caller supplies live home-page observations and a per-order durable checkpoint.
export async function copyMaster({app, master, target, inspectHome, renameField, save}) {
  if (!master?.trim() || !target?.trim() || master.trim() === target.trim()) {
    throw Error('Distinct master and order titles required');
  }
  async function menu(card, label) {
    const matches = (await inspectHome()).filter(item => item.title === card.title);
    if (matches.length !== 1 || !matches[0].point) throw Error('Draft position unconfirmed');
    await app.click(matches[0].point, {mouseButton: 'right'});
    const ax = await app.getAXState({emit: false, disableDiffing: true});
    const entries = ax.split('\n').map(line => line.match(/^\s*(\d+) (复制|重命名)(?:,|$)/))
      .filter(match => match && match[2] === label);
    if (entries.length !== 1) throw Error('Ambiguous menu action: ' + label);
    await app.click(Number(entries[0][1]));
  }

  const before = await inspectHome();
  const originals = before.filter(card => card.title === master);
  if (originals.length !== 1 || before.some(card => card.title === target)) {
    throw Error('Check master or existing order copy');
  }
  await save({phase: 'copy_pending', master, target, titles: before.map(card => card.title)});
  await menu(originals[0], '复制');
  const after = await inspectHome();
  const added = after.filter(card => !before.some(old => old.title === card.title));
  if (added.length !== 1 || !added[0].title.startsWith(master + '-副本') ||
      !after.some(card => card.title === master)) {
    throw Error('New copy unconfirmed');
  }
  const copy = added[0];
  await save({phase: 'rename_pending', master, target, temporary: copy.title});
  await menu(copy, '重命名');
  if (await renameField() !== copy.title) throw Error('Wrong rename field');
  await app.pressKey('super+a');
  await app.paste(target);
  if (await renameField() !== target) throw Error('Order title mismatch');
  await app.pressKey('Return');
  const final = await inspectHome();
  for (const title of [master, target]) {
    if (final.filter(card => card.title === title).length !== 1) throw Error('Title unconfirmed: ' + title);
  }
  await save({phase: 'copy_verified', master, target});
}
