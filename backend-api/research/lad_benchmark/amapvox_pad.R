# Plant area density from an AMAPVox voxel file, as the AMAPVox R package documents it:
# plantAreaDensity() divides each attenuation estimator by G(theta) of the voxel's mean
# beam angle for the given leaf angle distribution. Package defaults kept:
# pad.max = 5, pulse.min = 5.
#
# Units correction (disclosed in the README): the Java voxeliser writes angleMean in
# DEGREES (Shot.java: Math.toDegrees(acos(dz)); OutputVariable unit "degree"), while
# computeG() takes RADIANS (theta %% pi) and plantAreaDensity() passes angleMean to it
# unconverted. For any non-spherical distribution G is then evaluated at a wrong angle
# (spherical is unaffected: G = 0.5 at every angle). The primary output therefore passes
# the angle converted to radians (angle.name = "angleMeanRad"); with as_shipped = 1 the
# package's own default (angle.name = "angleMean") is used instead.
#
# Usage: Rscript amapvox_pad.R <in.vox> <out.csv> <as_shipped 0|1> <pad_max|default> <lad> [mu nu]
#   lad = "spherical" | "twoParamBeta" (then mu, nu in AMAPVox's own convention:
#   leaf inclination t = 2 thetaL / pi ~ Beta(shape1 = mu, shape2 = nu))
args <- commandArgs(trailingOnly = TRUE)
suppressPackageStartupMessages(library(AMAPVox))
vx <- readVoxelSpace(args[1])
as_shipped <- args[3] == "1"
padmax <- if (args[4] == "default") 5 else as.numeric(args[4])
lad <- args[5]
vx@data[, angleMeanRad := angleMean * pi / 180]
angle <- if (as_shipped) "angleMean" else "angleMeanRad"
vars <- c("transmittance", "attenuation_FPL_unbiasedMLE", "attenuation_PPL_MLE",
          "attenuation_FPL_biasedMLE")
vars <- vars[vars %in% names(vx@data)]
if (lad == "twoParamBeta") {
  pad <- plantAreaDensity(vx, variable.name = vars, lad = lad, angle.name = angle,
                          pad.max = padmax, mu = as.numeric(args[6]), nu = as.numeric(args[7]))
} else {
  pad <- plantAreaDensity(vx, variable.name = vars, lad = lad, angle.name = angle,
                          pad.max = padmax)
}
keep <- c("i", "j", "k", "nbSampling", "nbEchos", "lgTotal", "lMeanTotal", "angleMean")
keep <- keep[keep %in% names(vx@data)]
out <- cbind(vx@data[, ..keep], pad[, setdiff(names(pad), c("i", "j", "k")), with = FALSE])
data.table::fwrite(out, args[2])
