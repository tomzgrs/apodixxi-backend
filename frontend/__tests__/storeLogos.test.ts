import { getStoreLogo, hasStoreLogo, STORE_LOGOS } from '../src/storeLogos';

describe('store logo identity matching', () => {
  test.each(Object.entries(STORE_LOGOS))('preserves the exact brand %s', (brand, logo) => {
    expect(getStoreLogo(brand)).toEqual(typeof logo === 'string' ? { uri: logo } : logo);
  });

  test.each([
    'ΠΑΒΛΟΣ ΔΟΚΙΜΑΣΤΙΚΟΣ',
    'PABLOS TEST SHOP',
    'SMART SERVICES',
    'Μ',
    'MAR',
    'ΑΒΓ ΥΠΗΡΕΣΙΕΣ',
    'AB123 SERVICES',
    '',
    '   ',
  ])('does not assign a supermarket logo to %s', (name) => {
    expect(getStoreLogo(name)).toBeNull();
    expect(hasStoreLogo(name)).toBe(false);
  });

  test.each([
    ['ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ Α.Ε.', 'ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ'],
    ['AB VASILOPOULOS S.A.', 'AB VASILOPOULOS'],
    ['Κατάστημα (ΑΒ)', 'ΑΒ'],
    ['ΑΒ-ΒΑΣΙΛΟΠΟΥΛΟΣ', 'ΑΒ'],
    ['Μασούτης Α.Ε.', 'ΜΑΣΟΥΤΗΣ'],
    ['  my   market  ', 'MY MARKET'],
    ['THE MART Α.Ε.', 'THE MART'],
    ['ΣΥΝ.ΚΑ ΧΑΝΙΩΝ', 'ΣΥΝ.ΚΑ'],
    ['AVIN OIL Α.Ε.', 'AVIN'],
    ['ΠΡΟΒΙΝ SERVICES', null],
  ])('recognizes a complete brand in %s', (name, brand) => {
    if (brand === null) {
      expect(getStoreLogo(name)).toBeNull();
    } else {
      const logo = STORE_LOGOS[brand];
      expect(getStoreLogo(name)).toEqual(typeof logo === 'string' ? { uri: logo } : logo);
    }
  });
  test.each([
    ['ΣΚΛΑΒΕΝΙΤΗΣ', 'ΣΚΛΑΒΕΝΙΤΗΣ'],
    ['BAZAAR', 'BAZAAR'],
    ['ΚΡΗΤΙΚΟΣ', 'ΚΡΗΤΙΚΟΣ'],
    ['MARKET IN', 'MARKET IN'],
    ['ΣΥΝ.ΚΑ ΚΡΗΤΗΣ', 'ΣΥΝ.ΚΑ'],
    ['MY MARKET', 'MY MARKET'],
  ])('has a logo for the store name returned by receipt parsing: %s', (name, brand) => {
    const logo = STORE_LOGOS[brand];
    expect(getStoreLogo(name)).toEqual(typeof logo === 'string' ? { uri: logo } : logo);
  });
});
