import type { ImageSourcePropType } from 'react-native';

// Store logo URLs mapping
// Maps store names to their logo image URLs

type StoreLogo = string | number;

export const STORE_LOGOS: Record<string, StoreLogo> = {
  AVIN: require('../assets/images/avin.webp'),

  // Major Greek supermarket chains
  "ΜΑΣΟΥΤΗΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/j27j2dvf_1000077071.png",
  "MASOUTIS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/j27j2dvf_1000077071.png",
  
  "MARKET IN": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/r0x17unb_1000077079.png",
  "MARKETIN": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/r0x17unb_1000077079.png",
  
  "ΣΚΛΑΒΕΝΙΤΗΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/fo5lwyzr_1000077068.png",
  "SKLAVENITIS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/fo5lwyzr_1000077068.png",
  
  "ΘΑΝΟΠΟΥΛΟΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/t6g0ywx7_1000077067.png",
  "THANOPOULOS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/t6g0ywx7_1000077067.png",
  
  "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/bewsxvin_1000077072.jpg",
  "ΑΒ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/bewsxvin_1000077072.jpg",
  "AB VASILOPOULOS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/bewsxvin_1000077072.jpg",
  "AB": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/bewsxvin_1000077072.jpg",
  
  "JUMBO": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/zi4p5y9b_1000077085.webp",
  "ΤΖΑΜΠΟ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/zi4p5y9b_1000077085.webp",
  
  "LIDL": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/utth4145_1000077083.png",
  "ΛΙΝΤΛ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/utth4145_1000077083.png",
  
  "ΣΥΝ.ΚΑ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/pqs07mmr_1000077082.png",
  "SYNKA": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/pqs07mmr_1000077082.png",
  "ΣΥΝΚΑ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/pqs07mmr_1000077082.png",
  
  "ΓΑΛΑΞΙΑΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/v2uqqihi_1000077078.png",
  "GALAXIAS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/v2uqqihi_1000077078.png",
  
  "ΚΡΗΤΙΚΟΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/8snlw13y_1000077073.png",
  "KRITIKOS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/8snlw13y_1000077073.png",
  
  "ΕΓΝΑΤΙΑ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/a9vi09vw_1000077081.png",
  "EGNATIA": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/a9vi09vw_1000077081.png",
  "DISCOUNT MARKT": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/a9vi09vw_1000077081.png",
  
  "METRO": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/5k08nkcg_1000077070.png",
  "ΜΕΤΡΟ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/5k08nkcg_1000077070.png",
  "MY MARKET": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/5k08nkcg_1000077070.png",
  "MYMARKET": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/5k08nkcg_1000077070.png",
  
  "THE MART": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/b5eesjut_1000077086.jpg",
  "THEMART": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/b5eesjut_1000077086.jpg",
  "MART": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/b5eesjut_1000077086.jpg",
  
  "BAZAAR": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/k74xc8h1_bazaar.png",
  "ΜΠΑΖΑΡ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/k74xc8h1_bazaar.png",
  
  "ΜΟΥΣΤΑΚΑΣ": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/z033hy6d_image.png",
  "MOUSTAKAS": "https://customer-assets.emergentagent.com/job_deal-finder-396/artifacts/z033hy6d_image.png",
};

// Get a local or remote image source for a store, returns null if not found.
export function getStoreLogo(storeName: string): ImageSourcePropType | null {
  if (!storeName) return null;
  
  const normalize = (name: string) => name.normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toUpperCase()
    .trim()
    .replace(/\s+/g, ' ');
  const nameUpper = normalize(storeName);
  if (!nameUpper) return null;
  
  // Direct match
  if (STORE_LOGOS[nameUpper]) {
    const logo = STORE_LOGOS[nameUpper];
    return typeof logo === 'string' ? { uri: logo } : logo;
  }
  
  // Match complete brand names/tokens, never letters inside an unrelated name.
  // In particular, the short AB/ΑΒ aliases must not match a person's surname.
  // Do not reverse the comparison: a fragment of a brand is not a brand.
  for (const [key, logo] of Object.entries(STORE_LOGOS)) {
    const escapedKey = normalize(key).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const brandPattern = new RegExp(
      `(?:^|[^\\p{L}\\p{N}])${escapedKey}(?=$|[^\\p{L}\\p{N}])`, 'u'
    );
    if (brandPattern.test(nameUpper)) {
      return typeof logo === 'string' ? { uri: logo } : logo;
    }
  }
  
  return null;
}

// Check if store has a logo
export function hasStoreLogo(storeName: string): boolean {
  return getStoreLogo(storeName) !== null;
}
