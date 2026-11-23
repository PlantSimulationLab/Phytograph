# Apply rTwig (Morales & MacFarlane 2024, Forestry, doi:10.1093/forestry/cpae046)
# twig-radius correction to the published TreeQSM models of the Demol dataset,
# giving a "TreeQSM + rTwig" baseline for the QSM benchmark.
#
# Usage (from backend-api/), after export_treeqsm_cylinders.py:
#   Rscript research/qsm_benchmark/rtwig_demol.R
# Writes results/demol_rtwig.csv (tree, raw and corrected total / stem volume, m^3).

suppressPackageStartupMessages(library(rTwig))

args <- commandArgs(trailingOnly = FALSE)
here <- dirname(normalizePath(sub("--file=", "", args[grep("--file=", args)])))
cyl_dir <- file.path(here, "out", "demol", "treeqsm_cyl")  # export_treeqsm_cylinders.py
out_csv <- file.path(here, "results", "demol_rtwig.csv")
dir.create(dirname(out_csv), showWarnings = FALSE)

# Species twig radius (mm) from rTwig's `twigs` database. Pinus sylvestris,
# Fraxinus excelsior and Larix decidua are absent; genus means are used.
twig_mm <- c(FEXC = 2.51,   # Fraxinus spp.
             FSYL = 1.21,   # Fagus sylvatica
             LXDC = 0.59,   # Larix spp.
             PSYLA = 3.01,  # Pinus spp.
             PSYLB = 3.01)

vol <- function(r, l) sum(pi * r^2 * l)
rows <- list()
for (f in sort(list.files(cyl_dir, pattern = "\\.csv$", full.names = TRUE))) {
  tree <- sub("\\.csv$", "", basename(f))
  site <- gsub("[0-9]", "", tree)
  res <- tryCatch({
    cyl <- read.csv(f, check.names = FALSE)
    treeqsm_total <- vol(cyl$radius, cyl$length)
    treeqsm_stem <- vol(cyl$radius[cyl$BranchOrder == 0], cyl$length[cyl$BranchOrder == 0])
    cyl <- update_cylinders(cyl)
    cor <- correct_radii(cyl, twigRad = twig_mm[[site]])
    stem <- cor$BranchOrder == 0
    data.frame(tree = tree, twig_radius_mm = twig_mm[[site]],
               treeqsm_total_m3 = treeqsm_total, treeqsm_stem_m3 = treeqsm_stem,
               rtwig_total_m3 = vol(cor$radius, cor$length),
               rtwig_stem_m3 = vol(cor$radius[stem], cor$length[stem]))
  }, error = function(e) {
    message(tree, ": ", conditionMessage(e)); NULL
  })
  if (!is.null(res)) rows[[tree]] <- res
}
out <- do.call(rbind, rows)
write.csv(out, out_csv, row.names = FALSE)
cat(nrow(out), "trees written to", out_csv, "\n")
