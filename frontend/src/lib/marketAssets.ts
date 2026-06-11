export function marketLogo(symbol: string): string {
  return symbol.toUpperCase() === "SP500" ? "/sp500_logo.png" : "/hype_icon.png";
}

export function exchangeLogo(exchange: string): string {
  return exchange.toLowerCase() === "hyperliquid" ? "/HL_logo_2.png" : "/light_logo_full.svg";
}
